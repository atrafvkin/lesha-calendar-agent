import logging

import uvicorn

from app.config import Settings
from app.main import create_app

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
for name in ("httpx", "httpcore", "authlib", "sqlalchemy.engine"):
    logging.getLogger(name).setLevel(logging.WARNING)
settings = Settings()
uvicorn.run(create_app(settings), host="0.0.0.0", port=settings.port, access_log=False)
