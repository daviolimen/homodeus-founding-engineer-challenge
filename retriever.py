import json
from pathlib import Path

from rank_bm25 import BM25Okapi


def _tokenize(text: str) -> list[str]:
    tokens = text.lower().split()
    return [t for token in tokens for t in token.split("_") if t]


def _format_doc(app: str, api_name: str, doc: dict) -> str:
    lines = [f"{app}.{api_name}"]

    desc = doc.get("description", "")
    if desc:
        lines.append(f"  Description: {desc}")

    params = doc.get("parameters", [])
    if params:
        param_parts = []
        for p in params:
            name = p.get("name", "")
            typ  = p.get("type", "")
            req  = "required" if p.get("required") else "optional"
            pdesc = p.get("description", "")
            param_parts.append(f"{name} ({typ}, {req}){': ' + pdesc if pdesc else ''}")
        lines.append(f"  Params: {', '.join(param_parts)}")

    resp = doc.get("response_schemas", {})
    if resp:
        success = resp.get("success") or resp.get("200") or next(iter(resp.values()), None)
        if success is not None:
            resp_str = json.dumps(success)
            if len(resp_str) > 300:
                resp_str = resp_str[:300] + "..."
            lines.append(f"  Returns: {resp_str}")

    return "\n".join(lines)


class BM25Retriever:

    def __init__(self, docs_dir: str = "./api_docs_dump"):
        self.docs_dir = Path(docs_dir)
        self.docs: list[dict] = []
        self.corpus: list[list[str]] = []
        self.bm25: BM25Okapi | None = None
        self._load_docs()
        self._build_index()

    def _load_docs(self):
        loaded = 0
        for json_file in sorted(self.docs_dir.glob("*.json")):
            if json_file.name == "api_docs.json":
                continue
            with open(json_file) as f:
                app_data = json.load(f)
            app_name = json_file.stem

            for api_name, api_doc in app_data.items():
                description = api_doc.get("description", "")

                param_text = " ".join(
                    p.get("name", "") + " " + p.get("description", "")
                    for p in api_doc.get("parameters", [])
                )

                searchable = f"{api_name} {api_name} {api_name} {description} {param_text}"

                self.docs.append({
                    "app":         app_name,
                    "api":         api_name,
                    "description": description,
                    "full_doc":    api_doc,
                    "searchable":  searchable,
                })
                self.corpus.append(_tokenize(searchable))
                loaded += 1

        print(f"[Retriever] loaded {loaded} API docs from {self.docs_dir}")

    def _build_index(self):
        self.bm25 = BM25Okapi(self.corpus)
        print(f"[Retriever] BM25 index built ({len(self.docs)} docs)")

    def retrieve(self, query: str, top_k: int = 10) -> list[dict]:
        query_tokens = _tokenize(query)
        scores = self.bm25.get_scores(query_tokens).tolist()

        query_lower = query.lower()

        for i, doc in enumerate(self.docs):
            if doc["app"].lower() in query_lower:
                scores[i] *= 2.0

        for i, doc in enumerate(self.docs):
            api_tokens = set(_tokenize(doc["api"]))
            matches = sum(1 for t in query_tokens if t in api_tokens)
            if matches >= 2:
                scores[i] *= 1.5

        top_indices = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[:top_k]

        results = []
        for idx in top_indices:
            d = self.docs[idx]
            results.append({
                "app":         d["app"],
                "api":         d["api"],
                "description": d["description"],
                "full_doc":    d["full_doc"],
                "score":       scores[idx],
            })
        return results

    def retrieve_formatted(self, query: str, top_k: int = 10) -> str:
        results = self.retrieve(query, top_k)
        if not results:
            return "No relevant API docs found."

        parts = []
        for r in results:
            parts.append(_format_doc(r["app"], r["api"], r["full_doc"]))
        return "\n\n".join(parts)


_retriever_instance: BM25Retriever | None = None

def get_retriever(docs_dir: str = "./api_docs_dump") -> BM25Retriever:
    global _retriever_instance
    if _retriever_instance is None:
        _retriever_instance = BM25Retriever(docs_dir)
    return _retriever_instance

if __name__ == "__main__":
    r = get_retriever()
    queries = [
        "top 4 most played r&b songs across spotify song album playlist libraries",
        "send $20 to Alice on Venmo for dinner",
        "find unread emails from my boss in Gmail",
        "create a task in Todoist due tomorrow",
    ]
    for q in queries:
        print(f"\nQuery: {q[:60]}")
        print(r.retrieve_formatted(q, top_k=5))
        print("-" * 60)