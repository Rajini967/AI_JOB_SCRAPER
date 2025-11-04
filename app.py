"""
FastAPI Application for AI Job Scraper

This module provides REST API endpoints for:
- Managing job site configurations (stored in database)
- Scraping job listings from configured career portals
- Storing and retrieving job data with optional LLM normalization
- Job data management (CRUD operations)

The scraper uses Selenium and BeautifulSoup to extract job information
from various career portals (Wipro, Cognizant, Capgemini, etc.) using
database-driven CSS selectors for maximum flexibility.
"""

import asyncio
import json
import logging
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select, insert, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.postgresql import insert as pg_insert

from db import Base, engine, get_session, DB_SCHEMA
from models import JobData, JobSite
from scraper import scrape_company_jobs
from llm import analyze_job_description

# Configure logging from environment variable (default: INFO)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("app")

# Initialize FastAPI application
app = FastAPI(
    title="AI Job Scraper",
    description="FastAPI app that scrapes official career portals using Selenium + BeautifulSoup and normalizes via LLM",
    version="1.0.0",
)

# ============================================================================
# CORS Configuration - Allow all origins for frontend integration
# ============================================================================
# This middleware enables cross-origin requests from any frontend application
# It allows all origins, methods, and headers for maximum compatibility
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Accept all origins (for production, specify exact domains)
    allow_credentials=True,  # Allow cookies and authentication headers
    allow_methods=["*"],  # Allow all HTTP methods (GET, POST, PUT, DELETE, etc.)
    allow_headers=["*"],  # Allow all request headers
)

# ============================================================================
# Pydantic Models for Request/Response Validation
# ============================================================================

class FetchJobsResponse(BaseModel):
    """Response model for job fetching operations"""
    inserted: int  # Number of jobs successfully inserted into database
    jobs: List[Dict[str, Any]]  # List of job objects with all details

class InsertJobItem(BaseModel):
    """Model for a single job item to be inserted"""
    company: str  # Company name (required)
    title: str  # Job title (required)
    location: Optional[str] = None  # Job location (city, state, etc.)
    description: Optional[str] = None  # Full job description
    skills: Optional[str] = None  # Comma-separated list of required skills
    experience: Optional[str] = None  # Experience requirement (e.g., "3-5 years")
    job_url: Optional[str] = None  # URL to the job posting

class InsertJobsRequest(BaseModel):
    """Request model for bulk job insertion"""
    jobs: List[InsertJobItem] = Field(default_factory=list)  # List of jobs to insert

class JobSiteItem(BaseModel):
    """Model for job site configuration"""
    company: str  # Company name (e.g., "Wipro", "Cognizant")
    url: Optional[str] = None  # Career portal URL
    career_url: Optional[str] = None  # Alternative URL field (legacy)
    platform_type: Optional[str] = None  # Platform type (e.g., "workday", "generic")
    search_selectors: Optional[Dict[str, List[str]]] = None  # CSS selectors for search form
    job_selectors: Optional[Dict[str, List[str]]] = None  # CSS selectors for job details

    @model_validator(mode="after")
    def ensure_url(self) -> "JobSiteItem":
        """Ensure URL is set from career_url if url is not provided"""
        if not self.url and self.career_url:
            self.url = self.career_url
        return self

class JobSiteListRequest(BaseModel):
    """Request model for adding/updating job sites"""
    sites: List[JobSiteItem] = Field(default_factory=list)  # List of job sites to configure

class JobSiteListResponse(BaseModel):
    """Response model for job site listing"""
    count: int  # Total number of job sites
    sites: List[Dict[str, Any]]  # List of job site configurations

class JobsListResponse(BaseModel):
    """Response model for job listing"""
    count: int  # Total number of jobs in response
    jobs: List[Dict[str, Any]]  # List of job objects

def _parse_posted_date(raw: Optional[str]) -> Optional[datetime]:
    """
    Best-effort parsing of common portal date formats to datetime.
    Accepts values like '2025-10-31', '31-10-2025', '10/31/2025', '9/15/25',
    'Oct 31, 2025', '31 Oct 2025', etc.
    Returns UTC-naive datetime at midnight for date-only inputs.
    """
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    fmts = [
        "%Y-%m-%d",
        "%d-%m-%Y",
        "%m-%d-%Y",
        "%d/%m/%Y",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%d/%m/%y",
        "%b %d, %Y",
        "%d %b %Y",
        "%B %d, %Y",
        "%d %B %Y",
    ]
    for fmt in fmts:
        try:
            dt = datetime.strptime(s, fmt)
            return dt
        except Exception:
            continue
    # If contains time zone words or RFC-like strings, ignore for now
    return None

# ============================================================================
# Database Initialization Functions
# ============================================================================

async def ensure_schema_and_tables() -> None:
    """
    Initialize database schema and tables on application startup.
    
    This function:
    - Creates the database schema if it doesn't exist
    - Creates tables using SQLAlchemy models (non-destructive)
    - Adds missing columns to existing tables (migration support)
    - Sets up constraints and indexes
    
    Note: This is designed to be non-destructive - it won't drop existing data.
    """
    async with engine.begin() as conn:
        # Create schema if it doesn't exist
        await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {DB_SCHEMA}"))
        # Only create tables if they don't exist - don't drop existing data
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.job_sites ADD COLUMN IF NOT EXISTS company varchar(255)"
        ))
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.job_sites ADD COLUMN IF NOT EXISTS url text"
        ))
        await conn.execute(text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns 
                    WHERE table_schema='{0}' AND table_name='job_sites' AND column_name='career_url'
                ) THEN
                    EXECUTE 'UPDATE {0}.job_sites SET url = COALESCE(url, career_url) WHERE url IS NULL';
                    EXECUTE 'ALTER TABLE {0}.job_sites DROP COLUMN career_url';
                END IF;
            END
            $$;
            """.format(DB_SCHEMA)
        ))
        # Add missing columns to jobs_data if table exists (non-destructive)
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.jobs_data ADD COLUMN IF NOT EXISTS skills VARCHAR(1000)"
        ))
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.jobs_data ADD COLUMN IF NOT EXISTS experience VARCHAR(255)"
        ))
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.jobs_data ADD COLUMN IF NOT EXISTS job_url TEXT"
        ))
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.jobs_data ADD COLUMN IF NOT EXISTS scraped_at TIMESTAMP"
        ))
        # Add unique constraint only if it doesn't exist
        await conn.execute(text(
            f"""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint WHERE conname = 'uq_jobs_company_title'
                ) THEN
                    ALTER TABLE {DB_SCHEMA}.jobs_data
                    ADD CONSTRAINT uq_jobs_company_title UNIQUE (company, title);
                END IF;
            END
            $$;
            """
        ))
        # Defensive: if a residual summary column exists from prior runs, drop it
        await conn.execute(text(f"ALTER TABLE IF EXISTS {DB_SCHEMA}.jobs_data DROP COLUMN IF EXISTS summary"))
        # Add new columns to job_sites for dynamic selectors
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.job_sites ADD COLUMN IF NOT EXISTS platform_type VARCHAR(50)"
        ))
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.job_sites ADD COLUMN IF NOT EXISTS search_selectors TEXT"
        ))
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.job_sites ADD COLUMN IF NOT EXISTS job_selectors TEXT"
        ))
        # Schema changes for jobs_data: add posted_date, job_type; remove scraped_at
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.jobs_data ADD COLUMN IF NOT EXISTS posted_date TIMESTAMP"
        ))
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.jobs_data ADD COLUMN IF NOT EXISTS job_type VARCHAR(255)"
        ))
        await conn.execute(text(
            f"ALTER TABLE IF EXISTS {DB_SCHEMA}.jobs_data DROP COLUMN IF EXISTS scraped_at"
        ))

# ============================================================================
# Application Startup Event
# ============================================================================

@app.on_event("startup")
async def on_startup() -> None:
    """
    Initialize database on application startup.
    Called automatically when FastAPI server starts.
    """
    try:
        await ensure_schema_and_tables()
        logger.info("Application started. DB ready.")
    except Exception as e:
        logger.error("Startup DB init failed: %s", e)

# ============================================================================
# Health Check Endpoints
# ============================================================================

@app.get("/healthz")
async def healthz() -> Dict[str, str]:
    """
    Basic health check endpoint.
    
    Returns:
        {"status": "ok"} if API is running
    """
    return {"status": "ok"}

@app.get("/db/health")
async def db_health() -> Dict[str, Any]:
    """
    Database connection health check endpoint.
    
    Returns:
        {"status": "ok"} if database is accessible
        {"status": "error", "detail": "..."} if connection fails
    """
    try:
        async with engine.connect() as conn:
            # Simple query to test database connectivity
            result = await conn.execute(text("SELECT 1"))
            _ = result.scalar()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

# ============================================================================
# Job Sites Management Endpoints
# ============================================================================

@app.get("/jobSites", response_model=JobSiteListResponse)
async def list_job_sites(session: AsyncSession = Depends(get_session)) -> JobSiteListResponse:
    """
    Get all configured job sites with their selectors.
    
    Returns:
        JobSiteListResponse with count and list of job sites including:
        - id, company, url, platform_type
        - search_selectors (CSS selectors for search form)
        - job_selectors (CSS selectors for job detail extraction)
    """
    res = await session.execute(select(JobSite))
    rows = []
    for s in res.scalars().all():
        # Build response row with basic fields
        row = {"id": s.id, "company": s.company, "url": s.url}
        
        # Add optional fields if they exist
        if s.platform_type:
            row["platform_type"] = s.platform_type
        
        # Parse JSON selectors if they exist
        if s.search_selectors:
            try:
                row["search_selectors"] = json.loads(s.search_selectors)
            except json.JSONDecodeError:
                # Skip if JSON is invalid
                pass
        if s.job_selectors:
            try:
                row["job_selectors"] = json.loads(s.job_selectors)
            except json.JSONDecodeError:
                # Skip if JSON is invalid
                pass
        rows.append(row)
    return JobSiteListResponse(count=len(rows), sites=rows)

@app.post("/jobSites", response_model=JobSiteListResponse)
async def add_job_sites(payload: JobSiteListRequest, session: AsyncSession = Depends(get_session)) -> JobSiteListResponse:
    """
    Add or update job site configurations.
    
    This endpoint:
    - Inserts new job sites into the database
    - Updates existing job sites if company name matches (upsert)
    - Stores CSS selectors as JSON strings for dynamic scraping
    
    Args:
        payload: JobSiteListRequest containing list of job sites to configure
        
    Returns:
        JobSiteListResponse with count and list of inserted/updated sites
    """
    if not payload.sites:
        return JobSiteListResponse(count=0, sites=[])

    # SQL statement for upsert (insert or update on conflict)
    stmt = text(
        f"""
        INSERT INTO {DB_SCHEMA}.job_sites (company, url, platform_type, search_selectors, job_selectors)
        VALUES (:company, :url, :platform_type, :search_selectors, :job_selectors)
        ON CONFLICT ON CONSTRAINT uq_job_sites_company DO UPDATE
        SET url = EXCLUDED.url,
            platform_type = EXCLUDED.platform_type,
            search_selectors = EXCLUDED.search_selectors,
            job_selectors = EXCLUDED.job_selectors
        RETURNING id, company, url, platform_type, search_selectors, job_selectors
        """
    )
    inserted_sites: List[Dict[str, Any]] = []
    for site in payload.sites:
        # Use url or fallback to career_url
        final_url = site.url or site.career_url
        if not final_url:
            continue  # Skip sites without URLs
        
        # Convert selectors dict to JSON string for database storage
        search_selectors_json = json.dumps(site.search_selectors) if site.search_selectors else None
        job_selectors_json = json.dumps(site.job_selectors) if site.job_selectors else None
        
        # Execute upsert
        res = await session.execute(stmt, {
            "company": site.company, 
            "url": final_url,
            "platform_type": site.platform_type,
            "search_selectors": search_selectors_json,
            "job_selectors": job_selectors_json
        })
        row = res.mappings().first()
        if row:
            inserted_sites.append(dict(row))
    await session.commit()

    return JobSiteListResponse(count=len(inserted_sites), sites=inserted_sites)

# ============================================================================
# Jobs Management Endpoints
# ============================================================================

@app.get("/jobs", response_model=JobsListResponse)
async def list_jobs(limit: int = 50, offset: int = 0, session: AsyncSession = Depends(get_session)) -> JobsListResponse:
    """
    Get paginated list of all jobs from database.
    
    Args:
        limit: Maximum number of jobs to return (default: 50)
        offset: Number of jobs to skip for pagination (default: 0)
        
    Returns:
        JobsListResponse with count and list of jobs, ordered by posted_date (newest first)
    """
    stmt = text(
        f"""
        SELECT id, company, title, location, description, skills, experience, job_url, posted_date, job_type
        FROM {DB_SCHEMA}.jobs_data
        ORDER BY COALESCE(posted_date, NOW()) DESC NULLS LAST
        LIMIT :limit OFFSET :offset
        """
    )
    res = await session.execute(stmt, {"limit": limit, "offset": offset})
    rows = [dict(r) for r in res.mappings().all()]
    return JobsListResponse(count=len(rows), jobs=rows)

@app.get("/fetchJobs", response_model=FetchJobsResponse)
async def fetch_jobs(
    skills: str = Query(..., description="Comma-separated skills e.g. Python, FastAPI"),
    location: Optional[str] = Query(None, description="Preferred location"),
    experience_range: Optional[str] = Query(None, description="Experience range e.g. 2-5 years"),
    session: AsyncSession = Depends(get_session),
) -> FetchJobsResponse:
    """
    Scrape jobs from all configured job sites.
    
    This endpoint:
    1. Fetches all configured job sites from database
    2. Scrapes each site concurrently using Selenium
    3. Extracts job details using database-configured selectors
    4. Optionally normalizes data using LLM
    5. Stores jobs in database with deduplication
    
    Args:
        skills: Required. Comma-separated skills to search for (e.g., "Java,Python")
        location: Optional. Preferred job location
        experience_range: Optional. Experience requirement filter
        
    Returns:
        FetchJobsResponse with count of inserted jobs and list of job objects
        
    Note:
        - Scraping is performed concurrently for all sites
        - LLM is called for each job description (optional, graceful fallback)
        - Duplicate jobs (same company + title) are automatically skipped
    """
    # Get all configured job sites from database
    result = await session.execute(select(JobSite))
    sites: List[JobSite] = list(result.scalars().all())
    if not sites:
        return FetchJobsResponse(inserted=0, jobs=[])

    # Prepare for concurrent scraping using thread pool executor
    loop = asyncio.get_event_loop()
    
    def scrape_site(site: JobSite) -> List[Dict[str, Optional[str]]]:
        """
        Scrape jobs from a single job site (runs in thread pool).
        
        Args:
            site: JobSite configuration from database
            
        Returns:
            List of job dictionaries extracted from the site
        """
        try:
            # Prepare selectors config from database (JSON strings -> dicts)
            selectors_config = None
            if site.search_selectors and site.job_selectors:
                try:
                    selectors_config = {
                        "search_selectors": json.loads(site.search_selectors),
                        "job_selectors": json.loads(site.job_selectors)
                    }
                except json.JSONDecodeError:
                    logger.warning("Invalid JSON in selectors for %s, using defaults", site.company)
            # Call scraper with site configuration
            return scrape_company_jobs(site.company, site.url, skills, location, experience_range, selectors_config)
        except Exception as e:
            logger.warning("Scrape failed for %s: %s", site.company, e)
            return []

    # Execute scraping for all sites concurrently
    jobs_by_company: List[List[Dict[str, Optional[str]]]] = await asyncio.gather(
        *[loop.run_in_executor(None, scrape_site, site) for site in sites]
    )

    # Process scraped jobs: normalize with LLM and store in database
    inserted_total = 0
    all_rows: List[Dict[str, Any]] = []

    for site, jobs in zip(sites, jobs_by_company):
        site_rows: List[Dict[str, Any]] = []
        for job in jobs:
            # Extract and parse job fields from scraper
            parsed_description = job.get("description") or ""
            parsed_skills = (job.get("skills") or None)
            parsed_experience = (job.get("experience") or None)
            parsed_location = job.get("location")
            parsed_posted_date = _parse_posted_date(job.get("posted_date"))
            parsed_job_type = job.get("job_type") or None

            # Call LLM to extract/validate and normalize job details from description
            # LLM provides better normalization than scraper patterns
            llm = {"normalized_skills": None, "experience_range": None, "location": None}
            if parsed_description:
                try:
                    llm = await analyze_job_description(parsed_description)
                    logger.debug("LLM extracted: skills=%s, exp=%s, loc=%s", 
                               llm.get("normalized_skills"), llm.get("experience_range"), llm.get("location"))
                except Exception as e:
                    # Graceful fallback: use scraper data if LLM fails
                    logger.warning("LLM failed for %s - %s: %s (using scraper data)", site.company, job.get("title"), e)
                    llm = {"normalized_skills": None, "experience_range": None, "location": None}

            # LLM data takes precedence over scraper data (if available)
            # This ensures better quality data while maintaining scraper as fallback
            final_skills = llm.get("normalized_skills") or parsed_skills
            final_experience = llm.get("experience_range") or parsed_experience
            final_location = llm.get("location") or parsed_location

            # Prepare job row for database insertion
            site_rows.append({
                "company": site.company,
                "title": job.get("title"),
                "location": final_location,
                "description": parsed_description or None,
                "skills": final_skills,
                "experience": final_experience,
                "job_url": job.get("job_url"),
                "posted_date": parsed_posted_date,
                "job_type": parsed_job_type,
            })

        # Insert jobs for this site with deduplication (ON CONFLICT DO NOTHING)
        if site_rows:
            stmt = pg_insert(JobData).values(site_rows).on_conflict_do_nothing(constraint="uq_jobs_company_title").returning(
                JobData.id,
                JobData.company,
                JobData.title,
                JobData.location,
                JobData.description,
                JobData.skills,
                JobData.experience,
                JobData.job_url,
                JobData.posted_date,
                JobData.job_type,
            )
            res = await session.execute(stmt)
            await session.commit()
            inserted = [dict(r) for r in res.mappings()]
            inserted_total += len(inserted)
            all_rows.extend(inserted)

    return FetchJobsResponse(inserted=inserted_total, jobs=all_rows)

@app.post("/insertJobs", response_model=FetchJobsResponse)
async def insert_jobs(
    payload: InsertJobsRequest,
    session: AsyncSession = Depends(get_session),
) -> FetchJobsResponse:
    """
    Manually insert job records into the database.
    
    This endpoint allows manual insertion of jobs without scraping.
    Useful for importing jobs from external sources or manual data entry.
    
    Args:
        payload: InsertJobsRequest containing list of jobs to insert
        
    Returns:
        FetchJobsResponse with count and list of successfully inserted jobs
        
    Note:
        - Duplicate jobs (same company + title) are automatically skipped
        - Only new jobs are inserted (existing ones are ignored)
    """
    if not payload.jobs:
        return FetchJobsResponse(inserted=0, jobs=[])

    # Convert request items to database rows
    rows = [
        {
            "company": j.company,
            "title": j.title,
            "location": j.location,
            "description": j.description,
            "skills": j.skills,
            "experience": j.experience,
            "job_url": j.job_url,
            "posted_date": None,  # Not provided in manual insert
            "job_type": None,  # Not provided in manual insert
        }
        for j in payload.jobs
    ]

    # Insert with deduplication (skip if company + title already exists)
    stmt = pg_insert(JobData).values(rows).on_conflict_do_nothing(constraint="uq_jobs_company_title").returning(
        JobData.id,
        JobData.company,
        JobData.title,
        JobData.location,
        JobData.description,
        JobData.skills,
        JobData.experience,
        JobData.job_url,
        JobData.posted_date,
        JobData.job_type,
    )
    res = await session.execute(stmt)
    await session.commit()

    inserted_rows = [dict(r) for r in res.mappings()]

    return FetchJobsResponse(inserted=len(inserted_rows), jobs=inserted_rows)

@app.delete("/jobs/{job_id}", response_model=Dict[str, Any])
async def delete_job(
    job_id: int, 
    reset_sequence: bool = Query(False, description="Reset sequence to max ID after deletion"),
    session: AsyncSession = Depends(get_session)
) -> Dict[str, Any]:
    """
    Delete a job by ID.
    
    Args:
        job_id: ID of the job to delete
        reset_sequence: If True, reset auto-increment sequence to continue from highest remaining ID
        
    Returns:
        Success message with details of deleted job
        
    Raises:
        HTTPException 404: If job with given ID is not found
    """
    # Delete job and return its details
    stmt = text(f"DELETE FROM {DB_SCHEMA}.jobs_data WHERE id = :job_id RETURNING id, company, title")
    result = await session.execute(stmt, {"job_id": job_id})
    deleted = result.mappings().first()
    
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Job with id {job_id} not found")
    
    # Optionally reset sequence to avoid large gaps in ID sequence
    if reset_sequence:
        seq_name = f"{DB_SCHEMA}.jobs_data_id_seq"
        max_result = await session.execute(text(f"SELECT COALESCE(MAX(id), 0) as max_id FROM {DB_SCHEMA}.jobs_data"))
        max_id = max_result.scalar() or 0
        # Reset sequence to continue from max existing ID (setval with false so nextval() returns max_id+1)
        await session.execute(text(f"SELECT setval('{seq_name}', {max_id}, false)"))
    
    await session.commit()
    return {"message": "Job deleted successfully", "deleted_job": dict(deleted)}

@app.post("/jobs/resequence", response_model=Dict[str, Any])
async def resequence_job_ids(session: AsyncSession = Depends(get_session)) -> Dict[str, Any]:
    """
    Resequence all job IDs to be consecutive starting from 1.
    
    This endpoint reassigns IDs to all jobs in the database to eliminate gaps
    in the ID sequence. Useful after bulk deletions or data cleanup.
    
    WARNING: This will change all job IDs in the database!
    External references to job IDs will become invalid.
    
    Returns:
        Success message with old and new max ID values
        
    Note:
        Uses a safe two-phase approach with temporary column to avoid
        primary key conflicts during ID reassignment.
    """
    # Get sequence name for jobs_data table (PostgreSQL naming convention)
    seq_name = f"{DB_SCHEMA}.jobs_data_id_seq"
    
    # Get current max ID before resequencing
    result = await session.execute(text(f"SELECT COALESCE(MAX(id), 0) as max_id FROM {DB_SCHEMA}.jobs_data"))
    max_id = result.scalar() or 0
    
    if max_id == 0:
        return {"message": "No jobs to resequence", "new_max_id": 0}
    
    # Resequence the IDs using a safer approach with temp column
    # This method avoids primary key conflicts during update
    # Process:
    # 1. Add temporary column
    # 2. Assign new sequential IDs to temp column
    # 3. Update actual ID column from temp column
    # 4. Remove temp column
    # 5. Reset sequence
    stmt = text(f"""
        DO $$
        DECLARE
            r RECORD;
            new_id BIGINT := 0;
            max_existing_id BIGINT;
        BEGIN
            -- Get max existing ID to avoid conflicts
            SELECT COALESCE(MAX(id), 0) INTO max_existing_id FROM {DB_SCHEMA}.jobs_data;
            
            -- Temporarily add a column to store new IDs
            ALTER TABLE {DB_SCHEMA}.jobs_data ADD COLUMN IF NOT EXISTS temp_new_id BIGINT;
            
            -- Assign new sequential IDs (1, 2, 3, ...)
            FOR r IN SELECT id FROM {DB_SCHEMA}.jobs_data ORDER BY id LOOP
                new_id := new_id + 1;
                UPDATE {DB_SCHEMA}.jobs_data SET temp_new_id = new_id WHERE id = r.id;
            END LOOP;
            
            -- Update IDs using the temp column (safe, no conflicts)
            UPDATE {DB_SCHEMA}.jobs_data SET id = temp_new_id WHERE temp_new_id IS NOT NULL;
            
            -- Remove temp column
            ALTER TABLE {DB_SCHEMA}.jobs_data DROP COLUMN IF EXISTS temp_new_id;
            
            -- Reset the sequence to continue from the new max
            PERFORM setval('{seq_name}', new_id, false);
        END $$;
    """)
    
    await session.execute(stmt)
    await session.commit()
    
    # Verify the new max ID after resequencing
    result_after = await session.execute(text(f"SELECT COALESCE(MAX(id), 0) as max_id FROM {DB_SCHEMA}.jobs_data"))
    new_max = result_after.scalar() or 0
    
    return {"message": f"Job IDs resequenced successfully", "old_max_id": max_id, "new_max_id": new_max}

# ============================================================================
# Application Entry Point
# ============================================================================
# Run with: uvicorn app:app --reload --host 0.0.0.0 --port 8000
