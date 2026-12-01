import uvicorn

from nexusai.core.config import get_settings

if __name__ == "__main__":
    config = get_settings()
    uvicorn.run("nexusai.api.app:app", host=config.host, port=config.port)
