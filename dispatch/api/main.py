from fastapi import FastAPI

app = FastAPI(title="dispatch")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
