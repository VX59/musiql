import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from musiql_api.add_music_request_api import upload_job_router
from musiql_api.like_api import like_router
from musiql_api.model_visualization_api import model_visualization_router
from musiql_api.musiql_api import musiql_api_router
from musiql_api.nl_search_api import nl_search_router
from musiql_api.user_management_api import user_management_router
from nl_search.supervisor import start_nl_search, stop_nl_search


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Both are best effort: NL search failing to start must not stop the API
    # (e.g. under Lambda/Mangum, where multiprocessing may be unavailable).
    start_nl_search(app)
    try:
        yield
    finally:
        stop_nl_search(app)


app = FastAPI(lifespan=lifespan)

_assets_dir = "./musiql-desktop/dist/assets"
if os.path.isdir(_assets_dir):
    app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

app.include_router(musiql_api_router)
app.include_router(user_management_router)
app.include_router(upload_job_router)
app.include_router(model_visualization_router)
app.include_router(nl_search_router)
app.include_router(like_router)


def main():
    uvicorn.run(
        "musiql.server:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
    )
