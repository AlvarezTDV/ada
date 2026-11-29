"""Run ADA without an interactive console."""

import argparse
from functools import partial
import logging
import os
from pathlib import Path

from ada_adapters.file_logging import configure_redacted_file_logger
from ada_server.config import ConfigError, ServerConfig, load_secrets_file


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse diagnostics can interpolate supplied arguments.
        self.exit(2, "error: Invalid arguments. See --help.\n")


def build_app(config: ServerConfig, secrets: dict[str, str]):
    token = secrets.get("ADA_TOKEN", "")
    if not token:
        raise ConfigError("ADA_TOKEN is required in the secrets file")

    from ada_server.auth import COOKIE_TTL, TokenAuth

    # Reject invalid credentials before opening or creating the state database.
    try:
        TokenAuth(token, cookie_secure=config.cookie_secure, cookie_ttl=COOKIE_TTL)
    except ValueError:
        raise ConfigError("ADA_TOKEN does not meet the server credential requirements") from None

    from ada import create_session
    from ada_adapters.conversation_sqlite import SqliteConversationStore
    from ada_core.session_manager import SessionManager
    from ada_server.app import create_app

    session_factory = partial(create_session, provider=config.provider, headless=True)
    manager = SessionManager(session_factory, SqliteConversationStore(config.state_db_path))
    # The HTTP app owns the JobManager and the shutdown of both managers.
    return create_app(manager, session_factory().status, token=token,
                      cookie_secure=config.cookie_secure)


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__)
    parser.add_argument("--host", default=ServerConfig.host, help="Loopback address only")
    parser.add_argument("--port", type=int, default=ServerConfig.port)
    parser.add_argument("--provider", type=str.lower, choices=("groq", "local"),
                        default=ServerConfig.provider)
    parser.add_argument("--secrets-file", type=Path, help="Private file; defaults to ADA_SECRETS_FILE")
    parser.add_argument("--state-db", type=Path, default=ServerConfig.state_db_path)
    parser.add_argument("--log-file", type=Path, default=ServerConfig.log_path)
    parser.add_argument("--insecure-local-cookies", action="store_true", help="Local HTTP debugging only")
    args = parser.parse_args(argv)

    try:
        file_logger = configure_redacted_file_logger(args.log_file)
    except (OSError, ValueError):
        return 1  # No writable log destination; Task Scheduler receives failure.
    handler = file_logger.handlers[0]
    logging.raiseExceptions = False  # Do not fall back to stderr on logging failures.
    logging.basicConfig(handlers=[handler], level=logging.INFO, force=True)
    log = logging.getLogger("ada.server")
    try:
        config = ServerConfig(args.host, args.port, args.provider, args.state_db,
                              args.log_file, not args.insecure_local_cookies)
        path = args.secrets_file or os.getenv("ADA_SECRETS_FILE")
        if not path:
            raise ConfigError("Set --secrets-file or ADA_SECRETS_FILE")
        secrets = load_secrets_file(Path(path))
        # The existing providers and redactor consume these process-local variables.
        for key in ("ADA_TOKEN", "GROQ_API_KEY", "OPENCODE_SERVER_PASSWORD"):
            if key in secrets:
                os.environ[key] = secrets[key]
            else:
                os.environ.pop(key, None)
        cert, key = os.getenv("ADA_TLS_CERTFILE"), os.getenv("ADA_TLS_KEYFILE")
        if bool(cert) != bool(key):
            raise ConfigError("Set both ADA_TLS_CERTFILE and ADA_TLS_KEYFILE to enable HTTPS")

        import uvicorn

        app = build_app(config, secrets)
        host = "127.0.0.1" if config.host == "localhost" else config.host
        uvicorn.run(app, host=host, port=config.port, log_config=None, access_log=False,
                    proxy_headers=False, workers=1, timeout_graceful_shutdown=5,
                    ssl_certfile=cert, ssl_keyfile=key)
    except KeyboardInterrupt:
        return 0
    except ConfigError as error:
        log.error("%s", error)
        return 1
    except (Exception, SystemExit):
        log.exception("ADA server failed")
        return 1
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
