import logging

from aiohttp import web

from .api import build_app
from .config import Config


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.from_env()
    if cfg.admin_token_generated:
        logging.getLogger("foxtrotd").warning(
            "FOXTROTD_ADMIN_TOKEN is not set; generated admin token for this run: %s", cfg.admin_token)
    web.run_app(build_app(cfg), host=cfg.host, port=cfg.port, access_log=None)


if __name__ == "__main__":
    main()
