"""
SQLAlchemy ORM Models for Job Scraper Database

This module defines the database models:
- JobSite: Configuration for job portal sites (selectors, URLs, etc.)
- JobData: Scraped job listings with all extracted information

Models use SQLAlchemy 2.0 style with type annotations.
"""

import os
from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, DateTime, Integer, String, Text, UniqueConstraint, Index
from sqlalchemy.orm import Mapped, mapped_column

from db import Base

# Get database schema from environment (default: "mcb")
SCHEMA = os.getenv("DB_SCHEMA", "mcb")

# ============================================================================
# JobSite Model - Job Portal Configuration
# ============================================================================

class JobSite(Base):
    """
    Model for storing job portal site configurations.
    
    This table stores:
    - Company name and career portal URL
    - CSS selectors for search form (search_selectors)
    - CSS selectors for job detail extraction (job_selectors)
    - Platform type (e.g., "workday", "generic")
    
    Selectors are stored as JSON strings for flexibility.
    """
    __tablename__ = "job_sites"
    __table_args__ = (
        UniqueConstraint("company", name="uq_job_sites_company"),  # One config per company
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # Primary key
    company: Mapped[str] = mapped_column(String(255), nullable=False, index=True)  # Company name (unique)
    url: Mapped[str] = mapped_column(Text, nullable=True)  # Career portal URL
    platform_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, index=True)  # Platform type (workday, generic, etc.)
    search_selectors: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON: CSS selectors for search form
    job_selectors: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON: CSS selectors for job details

    def __repr__(self) -> str:
        """String representation for debugging"""
        return f"<JobSite id={self.id} company={self.company!r}>"

# ============================================================================
# JobData Model - Scraped Job Listings
# ============================================================================

class JobData(Base):
    """
    Model for storing scraped job listings.
    
    This table stores all job information extracted from career portals:
    - Basic info: company, title, location, URL
    - Details: description, skills, experience, job type
    - Metadata: posted date
    
    Duplicate jobs (same company + title) are prevented by unique constraint.
    """
    __tablename__ = "jobs_data"
    __table_args__ = (
        Index("ix_jobs_data_company_title", "company", "title"),  # Composite index for lookups
        Index("ix_jobs_data_posted_date", "posted_date"),  # Index for date-based queries
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)  # Primary key (BigInteger for large datasets)
    company: Mapped[str] = mapped_column(String(255), nullable=False, index=True)  # Company name
    title: Mapped[str] = mapped_column(String(500), nullable=False)  # Job title
    location: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)  # Job location (city, state, etc.)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # Full job description (unlimited length)
    skills: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)  # Required skills (comma-separated)
    experience: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # Experience requirement (e.g., "3-5 years")
    job_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # URL to original job posting
    posted_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)  # Date job was posted
    job_type: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # Employment type (Full-time, Contract, etc.)

    def __repr__(self) -> str:
        """String representation for debugging"""
        return f"<JobData id={self.id} company={self.company!r} title={self.title!r}>"
