"""
Database Configuration and Connection Management

This module handles:
- Database connection configuration from environment variables
- Async SQLAlchemy engine and session factory setup
- Database session dependency for FastAPI endpoints
- Schema configuration for multi-tenant database support
"""

import os
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base
from sqlalchemy import text
from sqlalchemy.engine import URL

from dotenv import load_dotenv

# Load environment variables from .env file if present
load_dotenv()

# ============================================================================
# Database Configuration from Environment Variables
# ============================================================================
DB_HOST = os.getenv("DB_HOST", "125.18.84.108")  # Database host address
DB_PORT = int(os.getenv("DB_PORT", "5432"))  # Database port (default: PostgreSQL)
DB_NAME = os.getenv("DB_NAME", "n8n")  # Database name
DB_USER = os.getenv("DB_USER", "n8n")  # Database username
# Do not set a real default for passwords; require env or empty
DB_PASSWORD = os.getenv("DB_PASSWORD", "")  # Database password (from environment)
DB_SCHEMA = os.getenv("DB_SCHEMA", "jobscarpper")  # PostgreSQL schema name
DB_CONNECT_TIMEOUT = int(os.getenv("DB_CONNECT_TIMEOUT", "5"))  # Connection timeout in seconds



# ============================================================================
# Database URL Construction
# ============================================================================
# Create PostgreSQL connection URL using asyncpg driver
# URL.create automatically escapes special characters in password
DATABASE_URL = URL.create(
    drivername="postgresql+asyncpg",  # Async PostgreSQL driver
    username=DB_USER,
    password=DB_PASSWORD,  # URL.create will escape special characters like '@'
    host=DB_HOST,
    port=DB_PORT,
    database=DB_NAME,
)

# ============================================================================
# SQLAlchemy Base and Engine Setup
# ============================================================================

# Base declarative class for all ORM models
Base = declarative_base()

# Create async database engine with connection pooling
# Configuration:
# - pool_pre_ping: Verify connections before using (prevents stale connections)
# - pool_size: Number of connections to maintain in pool
# - max_overflow: Additional connections allowed beyond pool_size
# - pool_timeout: Timeout for getting connection from pool
engine = create_async_engine(
    DATABASE_URL,
    pool_pre_ping=True,  # Verify connections are alive before using
    pool_size=5,  # Maintain 5 connections in pool
    max_overflow=10,  # Allow up to 10 additional connections when needed
    pool_timeout=30,  # Wait up to 30 seconds for connection from pool
    connect_args={"timeout": DB_CONNECT_TIMEOUT},  # Connection timeout
)

# Session factory for creating database sessions
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    expire_on_commit=False,  # Keep objects accessible after commit
    class_=AsyncSession,
)

# ============================================================================
# FastAPI Dependency for Database Sessions
# ============================================================================

async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency that provides an async database session.
    
    This function:
    - Creates a new database session for each request
    - Sets the default schema (search_path) for the session
    - Ensures session is properly closed after request completion
    - Yields session for use in endpoint handlers
    
    Usage:
        @app.get("/endpoint")
        async def my_endpoint(session: AsyncSession = Depends(get_session)):
            # Use session here
            pass
    """
    async with AsyncSessionLocal() as session:
        # Set default schema for this session (multi-tenant support)
        await session.execute(text(f"SET search_path TO {DB_SCHEMA}"))
        yield session
        # Session is automatically closed when exiting context manager
