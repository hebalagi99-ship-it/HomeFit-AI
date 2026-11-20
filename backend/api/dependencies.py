from fastapi import Request

from ..db import HomeFitDB


PROFILE_ID = "local"


def get_db(request: Request) -> HomeFitDB:
    return request.app.state.db
