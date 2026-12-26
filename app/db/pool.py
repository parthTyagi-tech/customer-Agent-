import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool


def create_app_pool(
    database_url: str,
    *,
    min_size: int = 1,
    max_size: int = 5,
    autocommit: bool = False,
) -> AsyncConnectionPool:
    """Create a psycopg3 async pool configured for Neon PgBouncer transaction pooling.

    prepare_threshold=None disables server-side named prepared statements, which avoids
    collision errors behind transaction poolers.
    """
    return AsyncConnectionPool(
        conninfo=database_url,
        min_size=min_size,
        max_size=max_size,
        open=False,
        check=AsyncConnectionPool.check_connection,
        max_idle=120.0,
        max_lifetime=900.0,
        kwargs={
            "autocommit": autocommit,
            "prepare_threshold": None,
            "row_factory": dict_row,
        },
    )


def create_checkpoint_pool(
    database_url: str,
    *,
    min_size: int = 1,
    max_size: int = 5,
) -> AsyncConnectionPool:
    """Create an autocommit pool for LangGraph AsyncPostgresSaver on Neon poolers."""
    return create_app_pool(
        database_url,
        min_size=min_size,
        max_size=max_size,
        autocommit=True,
    )


async def connect_direct(
    database_url: str,
    *,
    autocommit: bool = False,
) -> psycopg.AsyncConnection:
    """Open a single psycopg3 async connection safe for Neon transaction pooling."""
    return await psycopg.AsyncConnection.connect(
        conninfo=database_url,
        autocommit=autocommit,
        prepare_threshold=None,
        row_factory=dict_row,
    )
