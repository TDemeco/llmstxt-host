from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

from api.config import Settings
from api.orm import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def include_object(obj, name, type_, reflected, compare_to):
    # The queue library owns its tables and migrates them with its own
    # command. Alembic must never see them.
    if type_ == "table" and name.startswith("procrastinate_"):
        return False
    return True


def run_migrations_online() -> None:
    engine = create_engine(Settings().sqlalchemy_database_url)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_object=include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
