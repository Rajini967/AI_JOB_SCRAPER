"""
LLM Integration for Job Description Analysis

This module provides integration with LLM services (e.g., Ollama) to:
- Extract and normalize skills from job descriptions
- Extract experience requirements
- Extract location information

The LLM is used as an optional enhancement - if it fails, scraper data is used directly.
"""

import os
import re
from typing import Any, Dict, Optional

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# ============================================================================
# LLM Configuration
# ============================================================================
LLM_URL = os.getenv("LLM_URL", "http://125.18.84.108:11434/api/generate")  # LLM API endpoint (Ollama format)
LLM_MODEL = os.getenv("LLM_MODEL", "mistral:7b")  # LLM model name to use

# ============================================================================
# Custom Exceptions
# ============================================================================

class LLMError(Exception):
    """Custom exception for LLM-related errors"""
    pass

# ============================================================================
# LLM Analysis Function
# ============================================================================

@retry(
    reraise=True,
    stop=stop_after_attempt(int(os.getenv("SCRAPER_MAX_RETRIES", "3"))),  # Max retry attempts
    wait=wait_exponential(multiplier=1, min=1, max=10),  # Exponential backoff
    retry=retry_if_exception_type((httpx.HTTPError, LLMError)),  # Retry on HTTP errors
)
async def analyze_job_description(description: str) -> Dict[str, Optional[str]]:
    """
    Analyze job description using LLM to extract normalized fields.
    
    This function:
    - Sends job description to LLM with structured prompt
    - Extracts normalized_skills, experience_range, and location
    - Handles various LLM response formats (JSON, JSONL, plain text)
    - Returns None for fields that couldn't be extracted
    
    Args:
        description: Full job description text to analyze
        
    Returns:
        Dictionary with keys:
        - normalized_skills: Comma-separated list of technical skills
        - experience_range: Experience requirement (e.g., "3-5", "5+")
        - location: Job location (city or city, state)
        
        All values may be None if extraction fails.
        
    Note:
        - Uses retry mechanism with exponential backoff
        - Gracefully handles LLM failures (returns None values)
        - Designed to work with Ollama API format but handles variations
    """
    if not description:
        return {"normalized_skills": None, "experience_range": None, "location": None}

    # Prepare LLM request payload
    payload: Dict[str, Any] = {
        "model": LLM_MODEL,
        "prompt": (
            "Extract ONLY these 3 fields from the job description:\n"
            "- normalized_skills: List all technical skills, tools, frameworks, and technologies (comma-separated)\n"
            "- experience_range: Required years of experience (e.g., 2-5, 3+, 12-15, etc.)\n"
            "- location: Job location (city name or city, state)\n\n"
            "Return ONLY a labeled list in this exact format:\n"
            "normalized_skills: Python, FastAPI, PostgreSQL\n"
            "experience_range: 3-5\n"
            "location: Bangalore\n\n"
            f"Job Description: {description}"
        ),
        # Critical: disable streaming to avoid JSON lines parsing errors
        "stream": False,
    }

    # Make HTTP request to LLM API
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
        resp = await client.post(LLM_URL, json=payload)
        if resp.status_code >= 400:
            raise LLMError(f"LLM responded with status {resp.status_code}: {resp.text}")

        # Parse response - handle different formats (JSON, JSONL, plain text)
        text_body = resp.text
        raw_text: Optional[str] = None
        try:
            # Try standard JSON response first
            data = resp.json()
            if isinstance(data, dict):
                # Extract text from common response fields
                raw_text = (
                    data.get("response")
                    or data.get("output")
                    or data.get("text")
                )
        except Exception:
            # Fallback: try to parse concatenated JSONL lines
            # Some LLM servers send streaming format even when stream=False
            try:
                parts = [httpx.Response(200, text=line).json() for line in text_body.splitlines() if line.strip().startswith("{")]
                raw_text = " ".join([p.get("response", "") for p in parts if isinstance(p, dict)]) or text_body
            except Exception:
                # Final fallback: use raw text
                raw_text = text_body

    # Return empty result if no text extracted
    if not raw_text:
        return {"normalized_skills": None, "experience_range": None, "location": None}

    # ========================================================================
    # Extract Fields from LLM Response
    # ========================================================================
    
    def extract_field(name: str) -> Optional[str]:
        """
        Extract a specific field from LLM response text.
        
        Looks for patterns like "field_name: value" and extracts the value.
        Handles variations in formatting and removes trailing labels.
        
        Args:
            name: Field name to extract (e.g., "normalized_skills")
            
        Returns:
            Extracted value or None if not found
        """
        # More precise extraction - look for "field_name:" pattern
        # Match patterns like "location: Bangalore" or "location : Bangalore"
        pattern = re.compile(rf"{re.escape(name)}\s*:\s*([^\n]+)", re.IGNORECASE)
        match = pattern.search(raw_text)
        if match:
            value = match.group(1).strip().strip("-").strip()
            # Remove any trailing field labels (in case LLM concatenates fields)
            value = re.sub(r"\s*(normalized_skills|experience_range|location)\s*:.*$", "", value, flags=re.IGNORECASE)
            return value[:200] if value else None  # Limit length to 200 chars
        return None

    # Extract all three fields from LLM response
    return {
        "normalized_skills": extract_field("normalized_skills"),
        "experience_range": extract_field("experience_range"),
        "location": extract_field("location"),
    }
