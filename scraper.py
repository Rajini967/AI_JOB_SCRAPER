import os
import time
import re
import json
import logging
from typing import Dict, Iterable, List, Optional, Any

from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.common.exceptions import WebDriverException, TimeoutException, NoSuchElementException
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

HEADLESS = os.getenv("SELENIUM_HEADLESS", "true").lower() == "true"
MAX_RETRIES = int(os.getenv("SCRAPER_MAX_RETRIES", "5"))
PAGELOAD_TIMEOUT = int(os.getenv("SCRAPER_PAGELOAD_TIMEOUT", "50"))
MAX_PAGES_PER_SITE = int(os.getenv("SCRAPER_MAX_PAGES", "2"))
# Extract all jobs regardless of skill matching (default: True = extract all)
EXTRACT_ALL_JOBS = os.getenv("EXTRACT_ALL_JOBS", "true").lower() == "true"
# Max jobs to enrich from detail page (0 = enrich all)
MAX_ENRICH_JOBS = int(os.getenv("MAX_ENRICH_JOBS", "200"))

GENERIC_TITLES = {
    "home", "city", "state/province", "country/region", "cookie policy", "privacy policy", "terms of use",
    "fraud alert", "fraud awareness", "life at wipro", "experienced professionals", "early careers",
    "explore all jobs", "locations", "speakup", "about us", "industries", "services",
    "benelux", "germany and austria", "nordics", "poland", "portugal", "romania", "southern europe",
    "switzerland", "uk and ireland", "join our talent network", "english (united states)", "français (canada)",
    "wipro locations", "wipro.com",
    # Cognizant nav/locales to drop
    "jobs", "saved jobs", "clear filters", "india (english)", "united states (english)", "canada (english)",
    "uki (english)", "all other countries (english)",
    # Generic noise
    "job search", "search jobs",
}

NON_JOB_URL_SUBSTRINGS = [
    "search/#", "/content/", "/locations", "safelinks", "talentcommunity", "talent-network", "locale=",
    "/privacy", "/terms", "/contact", "/about", "#", "help", "profile", "login", "register",
    # Cognizant non-job and locale links
    "saved-jobs", "/us-en/", "/ca-en/", "/uki-en/", "/emea-en/", "/india-en/india-en/",
]

class ScraperError(Exception):
    pass

# helper extractors

def _extract_job_description_block(full_text: str) -> Optional[str]:
    idx = full_text.lower().find("job description")
    if idx != -1:
        sub = full_text[idx:]
        # drop known UI lines
        lines = [ln.strip() for ln in sub.split("\n") if ln.strip() and ln.strip().lower() not in {
            "apply now", "start", "please wait...", "start applying with linkedin", "search jobs"
        }]
        sub = "\n".join(lines)
        stop = re.search(r"\n(?:role purpose|responsibilities|requirements|mandatory skills|deliver|do)\b", sub, re.IGNORECASE)
        if stop:
            sub = sub[:stop.start()]
        return sub.strip()
    return None

def _extract_wipro_job_description(soup: BeautifulSoup, full_text: str) -> Optional[str]:
    """
    Specifically extract Wipro job description section.
    Looks for "Job Description:" and extracts the numbered list of responsibilities.
    """
    desc_text = None
    
    # Strategy 1: Find "Job Description:" text and get its parent container
    job_desc_label = soup.find(string=re.compile(r"Job\s+Description\s*:", re.IGNORECASE))
    if job_desc_label:
        # Find the parent container that holds the job description content
        parent = job_desc_label.find_parent(['div', 'section', 'article', 'main', 'li', 'td', 'tr', 'p'])
        
        if parent:
            # Get all text from the parent, starting after "Job Description:"
            parent_text = parent.get_text("\n", strip=True)
            
            # Find the position of "Job Description:" in the text
            desc_start = re.search(r"Job\s+Description\s*:", parent_text, re.IGNORECASE)
            if desc_start:
                # Extract everything after "Job Description:"
                desc_text = parent_text[desc_start.end():].strip()
                
                # Stop at specific Wipro markers
                stop_markers = [
                    r"Reinvent\s+your\s+world",
                    r"We\s+are\s+building\s+a\s+modern\s+Wipro",
                    r"We\s+are\s+an\s+end-to-end\s+digital",
                    r"Mandatory\s+Skills\s*:",
                    r"Experience\s*:",
                ]
                
                for marker in stop_markers:
                    match = re.search(marker, desc_text, re.IGNORECASE)
                    if match:
                        desc_text = desc_text[:match.start()].strip()
                        break
    
    # Strategy 2: If not found, try regex extraction from full_text
    if not desc_text or len(desc_text) < 50:
        desc_match = re.search(
            r"Job\s+Description\s*:\s*(.*?)(?:\n\s*(?:Reinvent\s+your\s+world|We\s+are\s+building|Mandatory\s+Skills|Experience\s*:|$))",
            full_text,
            re.IGNORECASE | re.DOTALL
        )
        if desc_match:
            desc_text = desc_match.group(1).strip()
    
    if desc_text:
        # Clean up the extracted text
        # Remove any leading navigation/cookie text that might have been included
        desc_text = re.sub(r"^.*?(?:Accept\s+All\s+Cookies|Press\s+Tab|Skip\s+to|Home|Careers|Language)\s*", "", desc_text, flags=re.IGNORECASE | re.DOTALL)
        
        # Remove location dropdown text
        desc_text = re.sub(r"\n(?:Germany and Austria|Poland|Romania|Switzerland|Benelux|Nordics|Portugal|Southern Europe|UK and Ireland)\s*\n", "\n", desc_text, flags=re.IGNORECASE | re.MULTILINE)
        
        # Remove repeated "Job Description" headers
        desc_text = re.sub(r"^Job\s+Description\s*:\s*", "", desc_text, flags=re.IGNORECASE | re.MULTILINE)
        
        # Clean up multiple newlines
        desc_text = re.sub(r"\n{3,}", "\n\n", desc_text)
        
        desc_text = desc_text.strip()
        
        # Validate it has substantial content (number lists, bullet points, etc.)
        if len(desc_text) > 100 and (re.search(r"\d+\.", desc_text) or "Design" in desc_text or "Develop" in desc_text):
            return desc_text
    
    return None


def _extract_experience(text: str) -> Optional[str]:
    """Extracts experience like '2-6', '3+', '2 to 6', '2 yrs', 'minimum 3 years'.
    Returns a normalized string such as '2-6' or '3+'.
    """
    # Normalize dashes
    t = text.replace("–", "-").replace("—", "-")
    # 1) Range: '2-6 years', '2 - 6 yrs', '2 to 6 years'
    m = re.search(r"(\d+)\s*(?:-|to)\s*(\d+)\s*(?:years?|yrs?)\b", t, re.IGNORECASE)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    # 2) Labeled range: 'Experience: 2 - 6 Years'
    m = re.search(r"experience\s*[:\-]?\s*(\d+)\s*(?:-|to)\s*(\d+)\s*(?:years?|yrs?)\b", t, re.IGNORECASE)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    # 3) Plus: '3+ years', '3 + years'
    m = re.search(r"(\d+)\s*\+\s*(?:years?|yrs?)\b", t, re.IGNORECASE)
    if m:
        return f"{m.group(1)}+"
    # 4) Minimum/At least: 'minimum 3 years', 'at least 4 yrs', '3 years of experience'
    m = re.search(r"(?:minimum|at least)\s*(\d+)\s*(?:years?|yrs?)\b", t, re.IGNORECASE)
    if m:
        return f"{m.group(1)}+"
    m = re.search(r"(\d+)\s*(?:years?|yrs?)\b[^\n]{0,25}?\bexperience\b", t, re.IGNORECASE)
    if m:
        return f"{m.group(1)}+"
    # 5) Bare labeled value: 'Experience 5-8'
    m = re.search(r"experience\s*[:\-]?\s*(\d+)\s*(?:-|to)\s*(\d+)(?!\s*(?:years?|yrs?))", t, re.IGNORECASE)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return None


def _extract_skills_basic(text: str) -> Optional[str]:
    vocab = ['python','java','javascript','typescript','react','angular','vue','node','spring','django','flask','fastapi',
             'aws','azure','gcp','docker','kubernetes','jenkins','sql','postgres','mysql','mongodb','redis','git','rest','graphql',
             'sap','oracle','erp','devops','ci/cd','data analysis','machine learning','ai','etl','spark','hadoop']
    t = text.lower()
    found = [kw for kw in vocab if kw in t]
    return ", ".join(sorted(set(found)))[:1000] if found else None

def _extract_skills_enhanced(text: str) -> List[str]:
    """
    Enhanced skills extraction that finds specific technologies mentioned in job descriptions.
    Returns a list of skill names found in the text.
    """
    skills = []
    text_lower = text.lower()
    
    # Comprehensive technology vocabulary - expanded list
    tech_vocab = {
        # Languages
        'python', 'java', 'javascript', 'typescript', 'c++', 'c#', '.net', 'go', 'rust', 'scala', 'kotlin',
        # Frameworks
        'django', 'flask', 'fastapi', 'spring', 'spring boot', 'react', 'angular', 'vue', 'node.js', 'node',
        # Cloud Platforms
        'aws', 'azure', 'gcp', 'google cloud',
        # AWS Services (specific)
        'ec2', 'lambda', 's3', 'rds', 'cloudformation', 'iam', 'codepipeline', 'codebuild', 'bedrock',
        'sns', 'sqs', 'cloudwatch', 'ecs', 'eks', 'elb', 'vpc', 'route53',
        # Tools & Technologies
        'docker', 'kubernetes', 'jenkins', 'git', 'github', 'gitlab', 'terraform', 'ansible',
        'sonarqube', 'datadog', 'gradle', 'jira', 'robot framework', 'selenium',
        # Databases
        'sql', 'postgresql', 'mysql', 'mongodb', 'redis', 'dynamodb',
        # Other
        'rest', 'graphql', 'devops', 'ci/cd', 'powershell', 'bash',
        'sqlalchemy', 'tkinter', 'microservices', 'serverless',
    }
    
    # Find exact matches (case-insensitive) with word boundaries
    found_skills = []
    for tech in tech_vocab:
        pattern = r'\b' + re.escape(tech.lower()) + r'\b'
        if re.search(pattern, text_lower):
            found_skills.append(tech)
    
    # Extract from parenthetical patterns like "AWS services (e.g., EC2, Lambda, S3, RDS, CloudFormation, IAM)"
    parenthetical_pattern = r'\([^)]*(?:e\.g\.|eg\.|example:)?\s*([A-Z0-9]{2,}(?:[,\s]+[A-Z0-9][a-zA-Z0-9]+)+)[^)]*\)'
    paren_matches = re.finditer(parenthetical_pattern, text, re.IGNORECASE)
    for match in paren_matches:
        techs_str = match.group(1)
        techs = [t.strip() for t in techs_str.split(",")]
        for tech in techs:
            tech_clean = tech.strip()
            if len(tech_clean) > 1 and tech_clean.lower() not in ["e.g", "eg", "etc", "and", "or"]:
                found_skills.append(tech_clean)
    
    # Extract capitalized tech acronyms/names (e.g., "EC2", "Lambda", "S3", "CodePipeline")
    # Pattern: 2+ uppercase letters, optionally followed by space and more words
    cap_pattern = r'\b([A-Z]{2,}(?:\s+[A-Z][a-zA-Z0-9]+)*)\b'
    cap_matches = re.finditer(cap_pattern, text)
    for match in cap_matches:
        tech = match.group(1).strip()
        # Skip common words and validate
        skip_words = {'AWS', 'API', 'UI', 'UX', 'HTML', 'CSS', 'XML', 'JSON', 'HTTP', 'HTTPS', 'URL', 'IDE', 'CI', 'CD'}
        if tech not in skip_words and 2 <= len(tech) <= 25:
            if tech not in found_skills:
                found_skills.append(tech)
    
    # Extract from "using X" or "with X" patterns
    using_pattern = r'(?:using|with|via|leverage|leveraging)\s+([A-Z][a-zA-Z0-9+/&\-]+(?:\s+[A-Z][a-zA-Z0-9+/&\-]+)*)'
    using_matches = re.finditer(using_pattern, text, re.IGNORECASE)
    for match in using_matches:
        tech = match.group(1).strip()
        if len(tech) > 1 and tech.lower() not in ["for", "the", "and", "or", "deployment", "monitoring"]:
            if tech not in found_skills:
                found_skills.append(tech)
    
    return found_skills

def _clean_description(desc: Optional[str]) -> Optional[str]:
    """
    Remove boilerplate and marketing text from job descriptions.
    """
    if not desc:
        return None
    
    # # Remove cookie consent and navigation boilerplate (common at start)
    # desc = re.sub(r"^.*?We use cookies.*?Accept All Cookies\s*", "", desc, flags=re.IGNORECASE | re.DOTALL)
    # desc = re.sub(r"^.*?Modify Cookie Preferences\s*", "", desc, flags=re.IGNORECASE | re.DOTALL)
    # desc = re.sub(r"^.*?Press Tab to Move to Skip to Content Link\s*", "", desc, flags=re.IGNORECASE)
    # desc = re.sub(r"^.*?Skip to main content\s*", "", desc, flags=re.IGNORECASE)
    
    # Remove navigation menus (Home, Life at, Careers, Locations, etc.)
    desc = re.sub(r"\n(?:Home|Life at [A-Za-z]+|Careers|Early Careers|Experienced Professionals|Locations|Join Our Talent Network|Login|Language|Search Jobs)\s*\n", "\n", desc, flags=re.IGNORECASE)
    desc = re.sub(r"^.*?Login\s*$", "", desc, flags=re.IGNORECASE | re.MULTILINE)
    desc = re.sub(r"^.*?Search Jobs\s*$", "", desc, flags=re.IGNORECASE | re.MULTILINE)
    
    # Remove repeated page title patterns
    desc = re.sub(r"^([A-Za-z\s-]+)\s+Job Details\s*\|\s*[A-Za-z\s]+\s*\n\1\s*\n", "", desc, flags=re.MULTILINE)
    
    # Stop at common boilerplate sections
    stop_markers = [
        r"The\s+Cognizant\s+community\s*:",
        r"The\s+Capgemini\s+community\s*:",
        r"The\s+Wipro\s+community\s*:",
        r"About\s+us\s*:",
        r"Join\s+our\s+talent\s+community",
        r"Haven't\s+found",
        r"Sign\s+up",
        r"Apply\s+now",
        r"Key\s+job\s+details",
        r"Job\s+number\s*:",
        r"Travel\s+required\s*:",
        r"Job\s+category\s*:",
        r"Date\s+published\s*:",
        r"Employment\s+type\s*:",
        r"Work\s+model\s*:",
        r"Disclaimer\s*:",
        r"Compensation\s+information",
        r"Applicants\s+may\s+be\s+required",
        r"If\s+you\s+have\s+a\s+disability",
        r"Cognizant\s+is\s+an\s+equal\s+opportunity",
        r"Capgemini\s+is\s+a\s+global\s+business",
        r"Wipro\s+is\s+an\s+equal\s+opportunity",
        r"www\.cognizant\.com",
        r"www\.capgemini\.com",
        r"www\.wipro\.com",
        r"Learn\s+how\s+Cognizant",
        r"Learn\s+how\s+Capgemini",
        r"Learn\s+how\s+Wipro",
        r"Get\s+Job\s+Alerts",
        r"Register\s*>",
        r"We're\s+building",
        r"#ReinventYourWorld",
        r"Join\s+Us",
        r"Explore\s+open\s+roles",
    ]
    
    for marker in stop_markers:
        match = re.search(marker, desc, re.IGNORECASE)
        if match:
            desc = desc[:match.start()].strip()
            break
    
    # Remove common boilerplate phrases that might appear in the middle
    desc = re.sub(r"\s*Save\s+Saved\s*", " ", desc, flags=re.IGNORECASE)
    desc = re.sub(r"\s*Apply\s+now\s*", " ", desc, flags=re.IGNORECASE)
    
    # Remove location dropdown text
    desc = re.sub(r"\n(?:Benelux|Germany and Austria|Nordics|Poland|Portugal|Romania|Southern Europe|Switzerland|UK and Ireland)\s*\n", "\n", desc, flags=re.IGNORECASE | re.MULTILINE)
    
    # Remove language options
    desc = re.sub(r"\n(?:English \(United States\)|Français \(Canada\)|ENG IN)\s*\n", "\n", desc, flags=re.IGNORECASE | re.MULTILINE)
    
    # Remove Wipro-specific closing statements
    desc = re.sub(r"\n\s*Reinvent\s+your\s+world.*$", "", desc, flags=re.IGNORECASE | re.DOTALL)
    desc = re.sub(r"\n\s*We\s+are\s+building\s+a\s+modern\s+Wipro.*$", "", desc, flags=re.IGNORECASE | re.DOTALL)
    desc = re.sub(r"\n\s*We\s+are\s+an\s+end-to-end\s+digital.*$", "", desc, flags=re.IGNORECASE | re.DOTALL)
    desc = re.sub(r"\n\s*business\s+partners\s+across\s+\d+\s+countries.*$", "", desc, flags=re.IGNORECASE | re.DOTALL)
    
    # Remove any remaining "www.wipro.com" references
    desc = re.sub(r"\s*www\.wipro\.com\s*", " ", desc, flags=re.IGNORECASE)
    
    result = desc.strip()
    return result if result else None


def _extract_label_value(lines: List[str], label: str) -> Optional[str]:
    # Find label in lines and return the next meaningful line that is not another label
    for i, ln in enumerate(lines):
        if ln.strip().lower().startswith(label.lower()):
            # value may be on same line after colon
            after = ln.split(":", 1)
            if len(after) == 2 and after[1].strip():
                return after[1].strip()
            # otherwise, search next non-empty non-label line
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines):
                val = lines[j].strip()
                # ignore if looks like another heading label
                if not val.endswith(":") and not any(val.lower().startswith(h) for h in ["posting start date", "employment type", "work model", "job title", "req id", "city", "state/province"]):
                    return val
    return None


def _enrich_from_detail_page(driver: webdriver.Chrome, job: Dict[str, Optional[str]], job_selectors: Optional[Dict[str, Any]] = None) -> Dict[str, Optional[str]]:
    job_url = job.get("job_url")
    if not job_url:
        return job
    
    logger = logging.getLogger("scraper")
    logger.info(f"Clicking on job detail page: {job.get('title')}")
    logger.debug(f"Job URL: {job_url}")
    
    try:
        # Navigate to job detail page (clicking on the job)
        driver.get(job_url)
        time.sleep(3)  # Wait for page to load
        
        # Accept cookies if any popup appears
        _accept_cookies(driver)
        
        # Scroll to trigger lazy loading
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(1)
        driver.execute_script("window.scrollTo(0, 0);")
        time.sleep(1)
        
        soup = BeautifulSoup(driver.page_source, "html.parser")
        
        # Validate we're on a job detail page, not search page
        page_title = soup.find("title")
        page_title_text = page_title.get_text(strip=True) if page_title else ""
        current_url_lower = driver.current_url.lower()
        current_url = driver.current_url
        
        logger.debug(f"Current URL after navigation: {current_url}, Page title: {page_title_text[:50]}")
        
        # Check if we're on search/filter page instead of job detail page
        if ("job-search" in current_url_lower and "/jobs/" in job_url.lower()) or \
           ("filter" in current_url_lower) or \
           ("search" in page_title_text.lower() and "job" in page_title_text.lower() and "detail" not in page_title_text.lower() and "apply" not in page_title_text.lower()):
            logger.warning(f"Landed on search/filter page instead of job detail page. URL: {current_url}")
            # Try to extract job ID from original URL and navigate correctly
            import urllib.parse as up
            if "/jobs/" in job_url:
                jobs_part = job_url.split("/jobs/")[-1].split("?")[0].split("/")[0]
                if jobs_part:
                    parsed = up.urlparse(job_url)
                    correct_url = f"{parsed.scheme}://{parsed.netloc}/careers/join-capgemini/jobs/{jobs_part}/"
                    logger.debug(f"Trying corrected job URL: {correct_url}")
                    driver.get(correct_url)
                    time.sleep(3)
                    # Accept cookies again after correction
                    _accept_cookies(driver)
                    # Re-scroll and re-parse
                    driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                    time.sleep(1)
                    driver.execute_script("window.scrollTo(0, 0);")
                    time.sleep(1)
                    soup = BeautifulSoup(driver.page_source, "html.parser")
                    # Re-check page title
                    page_title = soup.find("title")
                    page_title_text = page_title.get_text(strip=True) if page_title else ""
                    current_url = driver.current_url
                    logger.debug(f"After correction - URL: {current_url}, Title: {page_title_text[:50]}")
        
        full_text = ""
        lines = []

        # Use dynamic selectors from database if provided
        if job_selectors:
            logger.debug(f"Using job_selectors from database: {list(job_selectors.keys())}")
            logger.debug(f"Available selector fields: title={bool(job_selectors.get('title'))}, "
                        f"description={bool(job_selectors.get('description'))}, "
                        f"location={bool(job_selectors.get('location'))}, "
                        f"skills={bool(job_selectors.get('skills'))}, "
                        f"experience={bool(job_selectors.get('experience'))}, "
                        f"posted_date={bool(job_selectors.get('posted_date'))}, "
                        f"job_type={bool(job_selectors.get('job_type'))}")
            # Extract title using selectors (only if current title is bad)
            current_title = job.get("title", "")
            # Only extract new title if current one is bad (contains "Job name", "Job search", etc.)
            if "job name" in current_title.lower() or "job search" in current_title.lower() or not current_title:
                title_selectors = job_selectors.get('title', [])
                if title_selectors:
                    for sel in title_selectors:
                        elem = soup.select_one(sel)
                        if elem:
                            title_text = elem.get_text(strip=True)
                            # Skip page titles that are generic (like "Job search - Capgemini")
                            if title_text and not _is_generic_or_noise(title_text) and \
                               "job search" not in title_text.lower() and \
                               "search jobs" not in title_text.lower():
                                job["title"] = title_text
                                logger.debug(f"Extracted title using selector '{sel}': {title_text[:50]}")
                                break
            
            # Extract description using selectors
            desc_selectors = job_selectors.get('description', [])
            if desc_selectors:
                for sel in desc_selectors:
                    # Handle text-based selectors (like "Job Description")
                    if not sel.startswith(('.', '#', '[', 'h', 'main', 'article', 'div', 'section')):
                        # Search for text pattern
                        text_elem = soup.find(string=re.compile(re.escape(sel), re.IGNORECASE))
                        if text_elem:
                            parent = text_elem.find_parent(['div', 'section', 'article', 'main', 'li'])
                            if parent:
                                desc_text = parent.get_text("\n", strip=True)
                                # Clean description immediately to remove boilerplate
                                desc_text = _clean_description(desc_text)
                                # Validate it's not search page content and has substantial content
                                if desc_text and "Job Search" not in desc_text[:200] and \
                                   "Filter results" not in desc_text[:200] and \
                                   len(desc_text) > 100:  # Must be substantial content
                                    full_text = desc_text
                                    job["description"] = desc_text[:4000]  # CRITICAL: Set description in job dict
                                    logger.debug(f"Extracted description using text pattern '{sel}' ({len(desc_text)} chars)")
                                    break
                    else:
                        elem = soup.select_one(sel)
                        if elem:
                            desc_text = elem.get_text("\n", strip=True)
                            # Clean description immediately to remove boilerplate
                            desc_text = _clean_description(desc_text)
                            # Validate it's not search page content and has substantial content
                            if desc_text and "Job Search" not in desc_text[:200] and \
                               "Filter results" not in desc_text[:200] and \
                               len(desc_text) > 100:  # Must be substantial content
                                full_text = desc_text
                                job["description"] = desc_text[:4000]  # CRITICAL: Set description in job dict
                                logger.debug(f"Extracted description using selector '{sel}' ({len(desc_text)} chars)")
                                break
            
            # If full_text is still empty after selector extraction, populate it for use in fallback extraction
            if not full_text:
                body_text = soup.get_text("\n", strip=True)
                full_text = body_text
                logger.debug(f"Populated full_text from page content ({len(full_text)} chars) for fallback extraction")
            
            # Extract location using selectors
            loc_selectors = job_selectors.get('location', [])
            if loc_selectors:
                city_value = None
                state_value = None
                location_combined = None
                
                for sel in loc_selectors:
                    # Handle text-based selectors like "City:" or "State/Province:"
                    if not sel.startswith(('.', '#', '[', 'div', 'span', 'Location')):
                        # Check if this is a City or State/Province label
                        if "city:" in sel.lower() or sel.strip().lower() == "city":
                            # Extract city value
                            text_elem = soup.find(string=re.compile(r"City\s*:", re.IGNORECASE))
                            if text_elem:
                                parent = text_elem.find_parent(['div', 'section', 'span', 'p', 'li', 'td', 'tr'])
                                if parent:
                                    parent_text = parent.get_text("\n", strip=True)
                                    # Extract value after "City:"
                                    city_match = re.search(r"City\s*:\s*([^\n]+)", parent_text, re.IGNORECASE)
                                    if city_match:
                                        city_value = city_match.group(1).strip()
                                        # Clean up - remove any trailing labels
                                        city_value = re.sub(r"\s*(State/Province|Posting Start Date|Req Id|Job Title).*$", "", city_value, flags=re.IGNORECASE).strip()
                                        logger.debug(f"Extracted city using text pattern: {city_value}")
                        elif "state" in sel.lower() or "province" in sel.lower():
                            # Extract state/province value
                            text_elem = soup.find(string=re.compile(r"State/Province\s*:", re.IGNORECASE))
                            if text_elem:
                                parent = text_elem.find_parent(['div', 'section', 'span', 'p', 'li', 'td', 'tr'])
                                if parent:
                                    parent_text = parent.get_text("\n", strip=True)
                                    # Extract value after "State/Province:"
                                    state_match = re.search(r"State/Province\s*:\s*([^\n]+)", parent_text, re.IGNORECASE)
                                    if state_match:
                                        state_value = state_match.group(1).strip()
                                        # Clean up - remove any trailing labels
                                        state_value = re.sub(r"\s*(Posting Start Date|Req Id|Job Title|City).*$", "", state_value, flags=re.IGNORECASE).strip()
                                        logger.debug(f"Extracted state/province using text pattern: {state_value}")
                        else:
                            # Generic location extraction
                            text_elem = soup.find(string=re.compile(re.escape(sel), re.IGNORECASE))
                            if text_elem:
                                parent = text_elem.find_parent(['div', 'section', 'span', 'p'])
                                if parent:
                                    loc_text = parent.get_text(strip=True)
                                    # Extract value after label
                                    if ':' in loc_text:
                                        loc_text = loc_text.split(':', 1)[1].strip()
                                        # Clean up trailing labels
                                        loc_text = re.sub(r"\s*(State/Province|City|Posting Start Date|Req Id|Job Title).*$", "", loc_text, flags=re.IGNORECASE).strip()
                                    if loc_text and len(loc_text) < 200:
                                        location_combined = loc_text
                                        logger.debug(f"Extracted location using text pattern '{sel}': {loc_text}")
                    else:
                        elem = soup.select_one(sel)
                        if elem:
                            loc_text = elem.get_text(strip=True)
                            if ':' in loc_text:
                                loc_text = loc_text.split(':', 1)[1].strip()
                            if loc_text and len(loc_text) < 200:
                                location_combined = loc_text
                                logger.debug(f"Extracted location using selector '{sel}': {loc_text}")
                
                # Combine city and state if both found
                if city_value and state_value:
                    job["location"] = f"{city_value}, {state_value}"
                    logger.debug(f"Combined location: {job['location']}")
                elif city_value:
                    job["location"] = city_value
                    logger.debug(f"Using city only: {job['location']}")
                elif state_value:
                    job["location"] = state_value
                    logger.debug(f"Using state only: {job['location']}")
                elif location_combined:
                    job["location"] = location_combined

            # Extract posted_date using selectors
            date_selectors = job_selectors.get('posted_date', [])
            if date_selectors and not job.get("posted_date"):
                for sel in date_selectors:
                    try:
                        if not sel.startswith(('.', '#', '[', 'div', 'span')):
                            txt = soup.find(string=re.compile(re.escape(sel), re.IGNORECASE))
                            if txt:
                                container = txt.find_parent(['div', 'section', 'span', 'p'])
                                if container:
                                    val = container.get_text(strip=True)
                                    if ':' in val:
                                        val = val.split(':', 1)[1].strip()
                                    if val and len(val) < 100:
                                        job["posted_date"] = val
                                        logger.debug(f"Extracted posted_date using text pattern '{sel}': {val}")
                                        break
                        else:
                            el = soup.select_one(sel)
                            if el:
                                val = el.get_text(strip=True)
                                if ':' in val:
                                    val = val.split(':', 1)[1].strip()
                                if val and len(val) < 100:
                                    job["posted_date"] = val
                                    logger.debug(f"Extracted posted_date using selector '{sel}': {val}")
                                    break
                    except Exception:
                        continue

            # Extract experience using selectors
            exp_selectors = job_selectors.get('experience', [])
            if exp_selectors and not job.get("experience"):
                for sel in exp_selectors:
                    try:
                        if not sel.startswith(('.', '#', '[', 'div', 'span')):
                            # Handle text-based selectors like "Exp - " or "Experience:"
                            if "exp" in sel.lower() or "experience" in sel.lower():
                                # Look for various experience patterns including "Experience: 5-8 Years"
                                exp_patterns = [
                                    r"Experience\s*:\s*(\d+\s*-\s*\d+\s*Years?)",  # "Experience: 5-8 Years"
                                    r"Experience\s*:\s*(\d+\s*to\s*\d+\s*Years?)",  # "Experience: 5 to 8 Years"
                                    r"Experience\s*:\s*(\d+\+\s*Years?)",  # "Experience: 5+ Years"
                                    r"Experience\s*:\s*(\d+\s*Years?)",  # "Experience: 5 Years"
                                    r"Job\s+Description\s*-\s*Exp\s*-\s*(\d+\+)",  # "Job Description - Exp - 7+"
                                    r"Exp\s*-\s*(\d+\+)",  # "Exp - 7+"
                                    r"Exp\s*-\s*(\d+)",  # "Exp - 7"
                                    r"Experience\s*[:\-]\s*([^\n]+)",  # Generic "Experience: ..."
                                ]
                                for pattern in exp_patterns:
                                    exp_match = re.search(pattern, full_text, re.IGNORECASE)
                                    if exp_match:
                                        exp_val = exp_match.group(1).strip()
                                        # Normalize the value using _extract_experience for consistent format
                                        normalized_exp = _extract_experience(exp_val)
                                        if normalized_exp:
                                            job["experience"] = normalized_exp
                                            logger.debug(f"Extracted experience using pattern '{pattern}': {job['experience']}")
                                            break
                                        elif pattern in [r"Job\s+Description\s*-\s*Exp\s*-\s*(\d+\+)", r"Exp\s*-\s*(\d+\+)", r"Exp\s*-\s*(\d+)"]:
                                            # Direct digit patterns - normalize to add + if missing
                                            if not exp_val.endswith('+') and exp_val.isdigit():
                                                exp_val = f"{exp_val}+"
                                            job["experience"] = exp_val
                                            logger.debug(f"Extracted experience using pattern '{pattern}': {job['experience']}")
                                            break
                            else:
                                # Try to find text containing the selector
                                txt = soup.find(string=re.compile(re.escape(sel), re.IGNORECASE))
                                if txt:
                                    container = txt.find_parent(['div', 'section', 'span', 'p', 'li', 'td'])
                                    if container:
                                        val = container.get_text(strip=True)
                                        if ':' in val:
                                            val = val.split(':', 1)[1].strip()
                                        # Try to extract experience range from the value
                                        exp = _extract_experience(val)
                                        if exp:
                                            job["experience"] = exp
                                            logger.debug(f"Extracted experience using text pattern '{sel}': {exp}")
                                            break
                        else:
                            # CSS selector-based extraction
                            el = soup.select_one(sel)
                            if el:
                                val = el.get_text(strip=True)
                                if ':' in val:
                                    val = val.split(':', 1)[1].strip()
                                exp = _extract_experience(val)
                                if exp:
                                    job["experience"] = exp
                                    logger.debug(f"Extracted experience using selector '{sel}': {exp}")
                                    break
                    except Exception as e:
                        logger.debug(f"Error extracting experience with selector '{sel}': {e}")
                        continue
                
                # If still no experience found and we have selectors, try direct text search in full_text
                if not job.get("experience") and exp_selectors:
                    # Try to find "Experience:" pattern directly in full_text
                    exp_patterns_direct = [
                        r"Experience\s*:\s*(\d+\s*-\s*\d+\s*Years?)",  # "Experience: 5-8 Years"
                        r"Experience\s*:\s*(\d+\s*to\s*\d+\s*Years?)",  # "Experience: 5 to 8 Years"
                        r"Experience\s*:\s*(\d+\+\s*Years?)",  # "Experience: 5+ Years"
                        r"Experience\s*:\s*(\d+\s*Years?)",  # "Experience: 5 Years"
                        r"Experience\s*:\s*([^\n]+)",  # Generic catch-all
                    ]
                    for pattern in exp_patterns_direct:
                        exp_match = re.search(pattern, full_text, re.IGNORECASE)
                        if exp_match:
                            exp_val = exp_match.group(1).strip()
                            normalized_exp = _extract_experience(exp_val)
                            if normalized_exp:
                                job["experience"] = normalized_exp
                                logger.debug(f"Extracted experience using direct pattern '{pattern}': {job['experience']}")
                                break

            # Extract skills using selectors
            skills_selectors = job_selectors.get('skills', [])
            if skills_selectors and not job.get("skills"):
                skills_extracted = None
                for sel in skills_selectors:
                    try:
                        if not sel.startswith(('.', '#', '[', 'div', 'span', 'section')):
                            # Text-based selector - search for text pattern
                            txt = soup.find(string=re.compile(re.escape(sel), re.IGNORECASE))
                            if txt:
                                container = txt.find_parent(['div', 'section', 'span', 'p', 'li', 'td', 'tr'])
                                if container:
                                    skills_text = container.get_text("\n", strip=True)
                                    # Extract value after label if present
                                    if ':' in skills_text:
                                        skills_text = skills_text.split(':', 1)[1].strip()
                                    # Clean and split skills
                                    tokens = [t.strip(" -•\t\r\n") for t in re.split(r",|\n|;|•", skills_text) if t.strip()]
                                    tokens = [t for t in tokens if len(t) > 1 and not t.lower() in ["and", "or", "the", "a", "an"]]
                                    if tokens:
                                        skills_extracted = ", ".join(sorted(set(tokens)))[:1000]
                                        logger.debug(f"Extracted skills using text pattern '{sel}': {len(tokens)} skills")
                                        break
                        else:
                            # CSS selector-based extraction
                            el = soup.select_one(sel)
                            if el:
                                skills_text = el.get_text("\n", strip=True)
                                # Extract value after label if present
                                if ':' in skills_text:
                                    skills_text = skills_text.split(':', 1)[1].strip()
                                # Clean and split skills
                                tokens = [t.strip(" -•\t\r\n") for t in re.split(r",|\n|;|•", skills_text) if t.strip()]
                                tokens = [t for t in tokens if len(t) > 1 and not t.lower() in ["and", "or", "the", "a", "an"]]
                                if tokens:
                                    skills_extracted = ", ".join(sorted(set(tokens)))[:1000]
                                    logger.debug(f"Extracted skills using selector '{sel}': {len(tokens)} skills")
                                    break
                    except Exception as e:
                        logger.debug(f"Error extracting skills with selector '{sel}': {e}")
                        continue
                
                if skills_extracted:
                    job["skills"] = skills_extracted
                elif full_text:
                    # Fallback: try to extract skills from full_text using patterns
                    skills_patterns = [
                        r"(?:Mandatory Skills|Required Skills|Skills Required|Technical Skills|Key Skills|Must have skills?)\s*[:\-]\s*([^\n]+)",
                        r"Skills\s*[:\-]\s*([^\n]+)",
                        r"Required\s+Skills?\s*[:\-]\s*([^\n]+)",
                    ]
                    for pattern in skills_patterns:
                        msec = re.search(pattern, full_text, re.IGNORECASE | re.DOTALL)
                        if msec:
                            raw = msec.group(1).strip()
                            tokens = [t.strip(" -•\t\r\n") for t in re.split(r",|\n|;|•", raw) if t.strip()]
                            tokens = [t for t in tokens if len(t) > 1 and not t.lower() in ["and", "or", "the", "a", "an"]]
                            if tokens:
                                job["skills"] = ", ".join(sorted(set(tokens)))[:1000]
                                logger.debug(f"Extracted skills from full_text using pattern ({len(tokens)} skills)")
                                break

            # Extract job_type using selectors
            job_type_selectors = job_selectors.get('job_type', [])
            if job_type_selectors and not job.get("job_type"):
                for sel in job_type_selectors:
                    try:
                        if not sel.startswith(('.', '#', '[', 'div', 'span')):
                            txt = soup.find(string=re.compile(re.escape(sel), re.IGNORECASE))
                            if txt:
                                container = txt.find_parent(['div', 'section', 'span', 'p'])
                                if container:
                                    val = container.get_text(strip=True)
                                    if ':' in val:
                                        val = val.split(':', 1)[1].strip()
                                    if val and len(val) < 100:
                                        job["job_type"] = val
                                        logger.debug(f"Extracted job_type using text pattern '{sel}': {val}")
                                        break
                        else:
                            el = soup.select_one(sel)
                            if el:
                                val = el.get_text(strip=True)
                                if ':' in val:
                                    val = val.split(':', 1)[1].strip()
                                if val and len(val) < 100:
                                    job["job_type"] = val
                                    logger.debug(f"Extracted job_type using selector '{sel}': {val}")
                                    break
                    except Exception:
                        continue

        # Initialize variables used in fallback logic
        main_text = ""
        metadata_text = ""
        body_text = ""
        
        # Detect platform to use appropriate selectors (fallback if no dynamic selectors)
        url_lower = job_url.lower()
        is_capgemini = "capgemini.com" in url_lower
        is_wipro = "wipro.com" in url_lower or "careers.wipro.com" in url_lower
        
        if is_capgemini and not full_text:
            # Capgemini uses a two-pane layout: left pane (description) and right pane (metadata)
            # Get the entire page text first for pattern matching
            body_text = soup.get_text("\n", strip=True)
            
            # Right pane: Job metadata - try multiple selectors
            metadata_selectors = [
                "aside",
                "div[class*='metadata']",
                "div[class*='job-info']",
                "div[class*='sidebar']",
                "div[class*='job-sidebar']",
                "div[class*='right-panel']",
            ]
            
            metadata_text = ""
            metadata_element = None
            for selector in metadata_selectors:
                metadata_element = soup.select_one(selector)
                if metadata_element:
                    metadata_text = metadata_element.get_text("\n", strip=True)
                    logger.debug(f"Found metadata using selector: {selector}")
                    break
            
            # If metadata element not found, extract from body text patterns
            if not metadata_text:
                # Try to extract metadata section from body text
                metadata_pattern = r"(Ref\.\s+code|Posted\s+on|Experience\s+level|Contract\s+type|Location|Business\s+unit|Brand|Professional\s+communities)[^\n]*"
                metadata_matches = re.findall(metadata_pattern, body_text, re.IGNORECASE)
                if metadata_matches:
                    # Find the section containing these fields
                    metadata_start = body_text.lower().find("ref. code")
                    if metadata_start != -1:
                        # Extract a reasonable chunk after ref. code
                        metadata_text = body_text[metadata_start:metadata_start+500]
                        logger.debug("Extracted metadata from body text patterns")
            
            # Left pane: Main job description content
            main_selectors = [
                "main",
                "article",
                "div[class*='job-description']",
                "div[class*='job-content']",
                "div[class*='job-detail']",
                "div[class*='job-body']",
                "section[class*='job']",
            ]
            
            main = None
            for selector in main_selectors:
                elements = soup.select(selector)
                for el in elements:
                    # Prefer elements that contain "Your Profile" or job responsibilities
                    text = el.get_text(" ", strip=True)
                    if "your profile" in text.lower() or "responsibilities" in text.lower():
                        main = el
                        break
                if main:
                    break
                if elements:
                    main = elements[0]
                    break
            
            if not main:
                # Fallback: find by text content
                profile_section = soup.find(string=re.compile(r"Your Profile|Profile|YOUR PROFILE", re.IGNORECASE))
                if profile_section:
                    main = profile_section.find_parent(["div", "section", "article", "main"])
                if not main:
                    main = soup.find("body")
            
            main_text = main.get_text("\n", strip=True) if main else ""
            
            # Combine both panes for full text extraction
            full_text = f"{main_text}\n{metadata_text}" if metadata_text else main_text
            
            # Extract structured data from metadata pane (right side) or body text
            search_text = metadata_text if metadata_text else body_text
            
            # Location from metadata - try multiple patterns
            # Always try to extract location from detail page (overrides table extraction)
            current_location = job.get("location", "").strip()
            loc_extracted = False
            
            # Try patterns from metadata section first (right panel)
            loc_patterns = [
                r"Location\s*[:\-]\s*([^\n]+)",
                r"Location\s*:\s*([^\n]+)",
            ]
            for pattern in loc_patterns:
                loc_match = re.search(pattern, search_text, re.IGNORECASE)
                if loc_match:
                    loc = loc_match.group(1).strip()
                    # Clean location - remove any extra text that might be from next field
                    loc = re.sub(r"\s*(Experience|Contract|Business|Brand|Professional|Business\s+unit|Posted|Ref|Skills?|Specific).*$", "", loc, flags=re.IGNORECASE).strip()
                    # Remove trailing punctuation
                    loc = loc.rstrip(".,;")
                    # Validate location - must be a valid location name
                    if loc and len(loc) < 200:
                        loc_lower = loc.lower()
                        # Skip invalid locations - expanded list
                        invalid_locations = ["job", "job name", "country", "specific", "skills", "using", "python", "java", "react", 
                                            "angular", "spring", "frameworks", "services", "microservices", "applications",
                                            "tools", "technologies", "platform", "development", "testing", "api", "rest",
                                            "databases", "sql", "nosql", "devops", "cloud", "aws", "azure", "gcp"]
                        if loc_lower not in invalid_locations:
                            # Validate it looks like a location (has letters and spaces/comma, not just a tech term)
                            single_word_techs = loc_lower.split()[0] if loc_lower else ""
                            if single_word_techs in invalid_locations:
                                continue
                            # Accept any location that has letters and spaces or commas (multi-city)
                            if len(loc) > 2 and ("," in loc or " " in loc or loc.isalpha()):
                                job["location"] = loc
                                logger.debug(f"Extracted location from metadata: {job['location']}")
                                loc_extracted = True
                                break
            
            # If not found in metadata, try from description/main text
            if not loc_extracted:
                # Look for patterns like "Location: Bangalore" or "Location:\nBangalore"
                desc_patterns = [
                    r"Location\s*[:\-]\s*([^\n]+)",
                    r"Location\s*:\s*([^\n]+)",
                ]
               
            # Experience level from metadata
            if not job.get("experience"):
                exp_patterns = [
                    r"Experience\s+level\s*[:\-]\s*([^\n]+)",
                    r"Experience\s+level\s*:\s*([^\n]+)",
                ]
               
            # Posted date
            date_patterns = [
                r"Posted\s+on\s*[:\-]\s*([^\n]+)",
                r"Posted\s+on\s*:\s*([^\n]+)",
                r"Posting\s+Start\s+Date\s*[:\-]\s*([^\n]+)",
                r"Date\s+Posted\s*[:\-]\s*([^\n]+)",
            ]
            for pattern in date_patterns:
                date_match = re.search(pattern, search_text, re.IGNORECASE)
                if date_match:
                    job["posted_date"] = date_match.group(1).strip()
                    logger.debug(f"Extracted posted date: {job['posted_date']}")
                    break

            # Job type / Employment type
            if not job.get("job_type"):
                jt_patterns = [
                    r"Employment\s*Type\s*[:\-]\s*([^\n]+)",
                    r"Job\s*Type\s*[:\-]\s*([^\n]+)",
                    r"Contract\s*Type\s*[:\-]\s*([^\n]+)",
                ]
                for pattern in jt_patterns:
                    jt_match = re.search(pattern, search_text, re.IGNORECASE)
                    if jt_match:
                        val = jt_match.group(1).strip().rstrip('.,;')
                        if len(val) < 100:
                            job["job_type"] = val
                            logger.debug(f"Extracted job type: {job['job_type']}")
                            break
            
            # Extract skills from "Your Profile", "Common skills", and "Job description" sections (user requirement)
            skills_extracted = []
            
            # 1. Extract from "Your Profile" section
            profile_patterns = [
                r"Your\s+Profile\s*[:\-]?\s*(.*?)(?:\n\s*(?:What|Company|Capgemini|Your\s+Role|Common\s+Skills|Responsibilities)\s|$)",
                r"Profile\s*[:\-]?\s*(.*?)(?:\n\s*(?:What|Company|Capgemini|Your\s+Role|Common\s+Skills|Responsibilities)\s|$)",
                r"Requirements\s*[:\-]?\s*(.*?)(?:\n\s*(?:What|Company|Capgemini|Your\s+Role|Common\s+Skills|Responsibilities)\s|$)",
            ]
            
            for pattern in profile_patterns:
                profile_match = re.search(pattern, main_text, re.IGNORECASE | re.DOTALL)
                if profile_match:
                    profile_text = profile_match.group(1).strip()
                    logger.debug(f"Found 'Your Profile' section ({len(profile_text)} chars)")
                    
                    # Extract technologies from parenthetical patterns like "BDD frameworks (e.g., Cucumber)"
                    parenthetical_pattern = r'\([^)]*(?:e\.g\.|eg\.|example:)?\s*([A-Z0-9][a-zA-Z0-9\s]+(?:[,\s]+[A-Z0-9][a-zA-Z0-9\s]+)*)[^)]*\)'
                    paren_matches = re.finditer(parenthetical_pattern, profile_text, re.IGNORECASE)
                    for match in paren_matches:
                        techs_str = match.group(1)
                        # Split by commas and clean
                        techs = [t.strip() for t in techs_str.split(",")]
                        for tech in techs:
                            tech_clean = tech.strip()
                            # Skip common words
                            if tech_clean.lower() not in ["e.g", "eg", "etc", "and", "or", "example"] and len(tech_clean) > 1:
                                skills_extracted.append(tech_clean)
                    
                    # Extract technologies mentioned in bullet points
                    # Pattern: "Exposure to X" or "Familiarity with X" or "Knowledge of X" or "Experience with X"
                    tech_patterns = [
                        r"(?:Exposure\s+to|Familiarity\s+with|Knowledge\s+of|Experience\s+with|Understanding\s+of|Proficiency\s+in)\s+([A-Z][a-zA-Z0-9\s/\-+&]+(?:\([^)]+\))?)",
                        r"(?:using|with|in|via|leveraging)\s+([A-Z][a-zA-Z0-9\s/\-+&]+(?:\([^)]+\))?)",
                    ]
                    
                    for tech_pattern in tech_patterns:
                        matches = re.finditer(tech_pattern, profile_text, re.IGNORECASE)
                        for match in matches:
                            tech = match.group(1).strip()
                            # Remove parentheses content
                            tech = re.sub(r"\([^)]+\)", "", tech).strip()
                            # Split if it contains multiple techs (e.g., "Java, Python, JavaScript")
                            if "," in tech:
                                techs = [t.strip() for t in tech.split(",")]
                                for t in techs:
                                    if len(t) > 1 and t.lower() not in ["for", "the", "and", "or"]:
                                        skills_extracted.append(t)
                            else:
                                if len(tech) > 1 and tech.lower() not in ["for", "the", "and", "or", "tools", "platforms", "frameworks"]:
                                    skills_extracted.append(tech)
                    
                    # Use enhanced skills extraction as fallback
                    profile_skills_list = _extract_skills_enhanced(profile_text)
                    if profile_skills_list:
                        skills_extracted.extend(profile_skills_list)
                    
                    break
            
            # 2. Extract from "Common skills" section
            common_skills_patterns = [
                r"Common\s+Skills?\s*[:\-]?\s*(.*?)(?:\n\s*(?:What|Company|Capgemini|Your\s+Role|Your\s+Profile|Responsibilities)\s|$)",
            ]
            for pattern in common_skills_patterns:
                common_match = re.search(pattern, main_text, re.IGNORECASE | re.DOTALL)
                if common_match:
                    common_text = common_match.group(1).strip()
                    logger.debug(f"Found 'Common Skills' section ({len(common_text)} chars)")
                    # Extract technologies from this section
                    common_skills_list = _extract_skills_enhanced(common_text)
                    if common_skills_list:
                        skills_extracted.extend(common_skills_list)
                    break
            
            # 3. Extract from "Job description" section (technologies mentioned)
            job_desc_patterns = [
                r"Job\s+Description\s*[:\-]?\s*(.*?)(?:\n\s*(?:Your\s+Role|Your\s+Profile|Common\s+Skills|Requirements|Qualifications)\s|$)",
            ]
            for pattern in job_desc_patterns:
                job_desc_match = re.search(pattern, main_text, re.IGNORECASE | re.DOTALL)
                if job_desc_match:
                    job_desc_text = job_desc_match.group(1).strip()
                    logger.debug(f"Found 'Job Description' section ({len(job_desc_text)} chars)")
                    # Extract technologies from this section
                    job_desc_skills_list = _extract_skills_enhanced(job_desc_text)
                    if job_desc_skills_list:
                        skills_extracted.extend(job_desc_skills_list)
                    break
            
            # Combine all extracted skills
            if skills_extracted:
                # Clean and deduplicate
                cleaned_skills = []
                seen_skills = set()
                # Marketing/boilerplate phrases to exclude
                skip_phrases = {
                    "capgemini", "when you join", "interview tips", "to help you bring out", 
                    "its deep industry", "its strong over", "more than", "us and help", "us for",
                    "the way you", "this role", "this recruitment", "flexible work", "top-ups",
                    "healthy work life", "valuable certifications", "exceptional coding",
                    "cross-functional teams", "functional teams", "the development of",
                    "building and maintaining", "business goals", "integration architecture",
                    "design patterns", "agile environment", "product owners", "professional communities",
                    "key job details", "join our talent", "haven't found", "sign up", "apply now",
                    "save saved", "key responsibilities", "about us", "the cognizant community",
                    "minimum supervision", "own area of expertise", "teamwork and interacts",
                    "other software engineers", "the area of software engineering", "research",
                    "the following technologies", "engineering services", "defining",
                    "straight forward situations", "clients", "less-easy situations",
                    "strengths from strategy", "its strong", "its strong over", "us", "apply",
                    "js\napply", "ns\napply", "java\napply", "top-ups", "a team-oriented environment",
                    "nd nosql", "er", "nd", "se", "ry", "cp", "bs", "at least"
                }
                
                for skill in skills_extracted:
                    skill_clean = skill.strip()
                    skill_lower = skill_clean.lower()
                    
                    # Skip very common words
                    if skill_lower in ["for", "the", "and", "or", "with", "using", "via", "in", "an", "end", "es", "ot", "nd", "ql", "go db"]:
                        continue
                    # Skip if too short or too long (likely not a skill)
                    if len(skill_clean) < 2 or len(skill_clean) > 50:
                        continue
                    # Skip marketing phrases
                    skip_it = False
                    for phrase in skip_phrases:
                        if phrase in skill_lower:
                            skip_it = True
                            break
                    if skip_it:
                        continue
                    # Skip if contains multiple words that look like sentences
                    if len(skill_clean.split()) > 5:
                        continue
                    
                    if skill_lower not in seen_skills:
                        seen_skills.add(skill_lower)
                        cleaned_skills.append(skill_clean)
                
                if cleaned_skills:
                    job["skills"] = ", ".join(sorted(cleaned_skills))[:1000]
                    logger.debug(f"Extracted skills: {job['skills'][:150]}")
                else:
                    job["skills"] = None
            else:
                # No skills found - set to null as requested
                job["skills"] = None
                logger.debug("No skills found in job description")
        else:
            # Generic/Workday selectors
            main = soup.select_one("div[data-automation-id='jobPostingDescription']") or soup.find("main") or soup.find("article")
            full_text = (main.get_text("\n", strip=True) if main else soup.get_text("\n", strip=True))
        
        lines = [ln.strip() for ln in full_text.split("\n") if ln.strip()]

        # Description extraction
        # Try Wipro-specific extraction first
        if is_wipro and not job.get("description"):
            wipro_desc = _extract_wipro_job_description(soup, full_text if full_text else driver.page_source)
            if wipro_desc:
                # Clean the Wipro description
                desc = _clean_description(wipro_desc)
                if desc and len(desc) > 100:
                    job["description"] = desc[:4000]
                    logger.debug(f"Extracted Wipro description ({len(desc)} chars)")
                else:
                    job["description"] = None
            else:
                # Fallback to generic extraction for Wipro
                logger.debug("Wipro-specific extraction failed, using generic method")
        
        if is_capgemini:
            # For Capgemini, extract description from "YOUR TASKS" and "YOUR PROFILE" sections (user requirement from image)
            # Try multiple section patterns that Capgemini uses
            desc_sections = []
            
            # 1. Try "YOUR TASKS" section first
            tasks_patterns = [
                r"YOUR\s+TASKS\s*[:\-]?\s*(.*?)(?=\n\s*(?:YOUR\s+PROFILE|What|Company|Capgemini|Ref\.\s+code|$))",
                r"Your\s+Tasks\s*[:\-]?\s*(.*?)(?=\n\s*(?:Your\s+Profile|YOUR\s+PROFILE|What|Company|Ref\.\s+code|$))",
            ]
            for pattern in tasks_patterns:
                tasks_match = re.search(pattern, main_text, re.IGNORECASE | re.DOTALL)
                if tasks_match:
                    tasks_text = tasks_match.group(1).strip()
                    if tasks_text and len(tasks_text) > 30:
                        desc_sections.append(("YOUR TASKS", tasks_text))
                        logger.debug(f"Found 'YOUR TASKS' section ({len(tasks_text)} chars)")
                        break
            
            # 2. Try "YOUR PROFILE" section
            profile_patterns = [
                r"YOUR\s+PROFILE\s*[:\-]?\s*(.*?)(?=\n\s*(?:What|Company|Capgemini|Ref\.\s+code|$))",
                r"Your\s+Profile\s*[:\-]?\s*(.*?)(?=\n\s*(?:What|Company|Ref\.\s+code|$))",
            ]
            for pattern in profile_patterns:
                profile_match = re.search(pattern, main_text, re.IGNORECASE | re.DOTALL)
                if profile_match:
                    profile_text = profile_match.group(1).strip()
                    if profile_text and len(profile_text) > 30:
                        desc_sections.append(("YOUR PROFILE", profile_text))
                        logger.debug(f"Found 'YOUR PROFILE' section ({len(profile_text)} chars)")
                        break
            
            # 3. Fallback: try "Your Role" (older Capgemini format)
            if not desc_sections:
                role_patterns = [
                    r"Your\s+Role\s*[:\-]?\s*(.*?)(?=\n\s*(?:Your\s+Profile|YOUR\s+PROFILE|What|Company|Capgemini|Ref\.\s+code|$))",
                    r"In\s+this\s+role,\s+you\s+will\s*[:\-]?\s*(.*?)(?=\n\s*(?:Your\s+Profile|What|Company|$))",
                ]
                for pattern in role_patterns:
                    role_match = re.search(pattern, main_text, re.IGNORECASE | re.DOTALL)
                    if role_match:
                        role_text = role_match.group(1).strip()
                        if role_text and len(role_text) > 50:
                            desc_sections.append(("Your Role", role_text))
                            logger.debug(f"Found 'Your Role' section ({len(role_text)} chars)")
                            break
            
            # Combine sections if found
            if desc_sections:
                # Join all found sections
                desc = "\n\n".join([section[1] for section in desc_sections])
                # Clean description - remove location prefix if present
                # Remove patterns like "Wrocław, Poznań, Gdańsk\nPython Developer" at start
                desc = re.sub(r"^[A-Z][a-z]+(?:\s*,\s*[A-Z][a-z]+)*[\s\n]+[A-Z][^A-Z]*?\n", "", desc, flags=re.MULTILINE)
                desc = re.sub(r"^[A-Z][a-z]+(?:\s+\([^)]+\))?\s*\n\s*[A-Z][^A-Z]*\n\s*Apply\s+now\s*\n", "", desc, flags=re.MULTILINE)
                # Remove boilerplate text
                desc = _clean_description(desc)
                if desc:
                    desc = desc[:4000]
                    job["description"] = desc
                    logger.debug(f"Extracted Capgemini description from {len(desc_sections)} sections ({len(desc)} chars)")
                else:
                    job["description"] = None
            else:
                # If no sections found, try fallback: extract main text up to "Your Profile" or boilerplate markers
                logger.warning("Could not find YOUR TASKS/YOUR PROFILE sections for Capgemini job, using fallback")
                # Fallback: use main text but stop at "YOUR PROFILE" or boilerplate
                desc_fallback = main_text
                if desc_fallback:
                    # Stop at "Your Profile" or other markers
                    for marker in ["What You'll Love", "YOUR PROFILE", "Ref. code", "Posted on", "The Cognizant community", "About us"]:
                        if marker in desc_fallback:
                            desc_fallback = desc_fallback.split(marker)[0].strip()
                            break
                    # Remove location prefix from fallback too
                    desc_fallback = re.sub(r"^[A-Z][a-z]+(?:\s*,\s*[A-Z][a-z]+)*[\s\n]+[A-Z][^A-Z]*?\n", "", desc_fallback, flags=re.MULTILINE)
                    if desc_fallback and len(desc_fallback) > 50:
                        desc_fallback = _clean_description(desc_fallback)
                        if desc_fallback:
                            job["description"] = desc_fallback[:4000]
                        else:
                            job["description"] = None
                    else:
                        job["description"] = None
                else:
                    job["description"] = None
            
            # If full_text was extracted using dynamic selectors, use it (even for Capgemini)
            if full_text and not job.get("description"):
                desc = _clean_description(full_text)
                if desc:
                    job["description"] = desc[:4000]
                    logger.debug(f"Using description from dynamic selectors ({len(desc)} chars)")
        else:
            # If full_text was extracted using dynamic selectors, use it directly
            if full_text:
                # Validate it's not search page content before using
                if "Job Search" not in full_text[:300] and "Filter results" not in full_text[:300] and len(full_text) > 100:
                    # full_text might already be cleaned, but clean again to be sure
                    desc = _clean_description(full_text)
                    if desc:
                        job["description"] = desc[:4000]
                        logger.debug(f"Using description from dynamic selectors ({len(desc)} chars)")
                    else:
                        # Try extracting from main content area as fallback
                        main = soup.select_one("main, article, div[class*='job'], div[class*='content'], div[class*='description']")
                        if main:
                            main_text = main.get_text("\n", strip=True)
                            desc = _clean_description(main_text)
                            if desc and len(desc) > 100:
                                job["description"] = desc[:4000]
                                logger.debug(f"Using description from main content area ({len(desc)} chars)")
                            else:
                                job["description"] = None
                        else:
                            logger.warning(f"Skipping description - appears to be search page content")
                            job["description"] = None
                else:
                    # Try extracting from main content area
                    main = soup.select_one("main, article, div[class*='job'], div[class*='content'], div[class*='description']")
                    if main:
                        main_text = main.get_text("\n", strip=True)
                        desc = _clean_description(main_text)
                        if desc and len(desc) > 100 and "Job Search" not in desc[:300]:
                            job["description"] = desc[:4000]
                            logger.debug(f"Using description from main content area ({len(desc)} chars)")
                        else:
                            job["description"] = None
                    else:
                        logger.warning(f"Skipping description - appears to be search page content")
                        job["description"] = None
            else:
                # Description from Job Description block (generic fallback)
                # Try Wipro-specific extraction if it's a Wipro job
                if is_wipro and not job.get("description"):
                    wipro_desc = _extract_wipro_job_description(soup, full_text if full_text else driver.page_source)
                    if wipro_desc:
                        desc = _clean_description(wipro_desc)
                        if desc and len(desc) > 100:
                            job["description"] = desc[:4000]
                            logger.debug(f"Extracted Wipro description in fallback ({len(desc)} chars)")
                        else:
                            job["description"] = None
                    else:
                        job["description"] = None
                
                # If still no description, try generic methods
                if not job.get("description"):
                    # Try to get main content first
                    main = soup.select_one("main, article, div[class*='job'], div[class*='content'], div[class*='description']")
                    if main:
                        main_text = main.get_text("\n", strip=True)
                        desc = _clean_description(main_text)
                        if desc and len(desc) > 100 and "Job Search" not in desc[:300]:
                            job["description"] = desc[:4000]
                            logger.debug(f"Extracted description from main content ({len(desc)} chars)")
                        else:
                            job["description"] = None
                    else:
                        # Fallback to old method
                        desc = _extract_job_description_block(full_text) or full_text
                        if desc and "Job Search" not in desc[:300] and len(desc) > 100:
                            # Remove boilerplate text
                            desc = _clean_description(desc)
                            job["description"] = desc[:4000]
                            logger.debug(f"Extracted description ({len(desc)} chars)")
                        else:
                            logger.warning(f"Skipping description - appears to be search page or empty content")
                            job["description"] = None

        # Location extraction - already handled in Capgemini section above
        if not is_capgemini:
            # Generic location extraction - try to extract City and State/Province
            if not job.get("location"):
                city = _extract_label_value(lines, "City")
                state = _extract_label_value(lines, "State/Province")
                if (city or state):
                    loc = ", ".join([p for p in [city, state] if p])
                    if loc:
                        job["location"] = loc
                
                # Also try direct regex extraction from full_text if not found
                if not job.get("location"):
                    city_match = re.search(r"City\s*:\s*([^\n]+)", full_text, re.IGNORECASE)
                    state_match = re.search(r"State/Province\s*:\s*([^\n]+)", full_text, re.IGNORECASE)
                    city_val = city_match.group(1).strip() if city_match else None
                    state_val = state_match.group(1).strip() if state_match else None
                    # Clean values
                    if city_val:
                        city_val = re.sub(r"\s*(State/Province|Posting Start Date|Req Id|Job Title).*$", "", city_val, flags=re.IGNORECASE).strip()
                    if state_val:
                        state_val = re.sub(r"\s*(Posting Start Date|Req Id|Job Title|City).*$", "", state_val, flags=re.IGNORECASE).strip()
                    if city_val and state_val:
                        job["location"] = f"{city_val}, {state_val}"
                    elif city_val:
                        job["location"] = city_val
                    elif state_val:
                        job["location"] = state_val

        # Skills extraction - only for non-Capgemini (Capgemini skills already extracted above)
        # Or if Capgemini didn't find skills, try generic extraction
        if not is_capgemini:
            skills_section = None
            
            # Try structured skills sections first
            skills_patterns = [
                r"(?:Mandatory Skills|Required Skills|Skills Required|Technical Skills|Key Skills)\s*[:\-]\s*(.*?)(?:\n\s*(?:Experience|Education|Qualification|Location|Responsibilities|Key|About|Job|Description|Requirements)\s*[:\-]|$)",
                r"Skills\s*[:\-]\s*(.*?)(?:\n\n|\n\s*[A-Z][^\n]*[:\-]|$)",
                r"Required\s+Skills?\s*[:\-]\s*(.*?)(?:\n\n|\n\s*[A-Z][^\n]*[:\-]|$)",
            ]
            
            for pattern in skills_patterns:
                msec = re.search(pattern, full_text, re.IGNORECASE | re.DOTALL)
                if msec:
                    raw = msec.group(1).strip()
                    # Clean and split skills
                    tokens = [t.strip(" -•\t\r\n") for t in re.split(r",|\n|;|•", raw) if t.strip()]
                    tokens = [t for t in tokens if len(t) > 1 and not t.lower() in ["and", "or", "the", "a", "an"]]
                    if tokens:
                        skills_section = ", ".join(sorted(set(tokens)))[:1000]
                        logger.debug(f"Extracted {len(tokens)} skills from section")
                        break
            
            # Fallback to basic keyword extraction
            if not skills_section:
                basic = _extract_skills_basic(full_text)
                if basic:
                    skills_section = basic
                    logger.debug("Extracted skills using basic keyword matching")
            
            if skills_section:
                job["skills"] = skills_section
        elif is_capgemini and not job.get("skills"):
            # Capgemini but no skills found - try enhanced extraction from full text
            enhanced_skills = _extract_skills_enhanced(full_text)
            if enhanced_skills:
                job["skills"] = ", ".join(sorted(enhanced_skills))[:1000]
                logger.debug(f"Extracted Capgemini skills using enhanced method: {job['skills'][:150]}")
            else:
                job["skills"] = None

        # Experience extraction (keep existing if present, otherwise extract)
        if not job.get("experience"):
            # Prioritize "Experience:" patterns first (most common format)
            exp_patterns = [
                r"Experience\s*:\s*(\d+\s*-\s*\d+\s*Years?)",  # "Experience: 5-8 Years"
                r"Experience\s*:\s*(\d+\s*to\s*\d+\s*Years?)",  # "Experience: 5 to 8 Years"
                r"Experience\s*:\s*(\d+\+\s*Years?)",  # "Experience: 5+ Years"
                r"Experience\s*:\s*(\d+\s*Years?)",  # "Experience: 5 Years"
                r"Experience\s*:\s*([^\n]+)",  # Generic "Experience: ..."
                r"Job\s+Description\s*-\s*Exp\s*-\s*(\d+\+)",  # Wipro format: "Job Description - Exp - 7+"
                r"Exp\s*-\s*(\d+\+)",  # Simple: "Exp - 7+"
                r"Exp\s*-\s*(\d+)",  # Without plus: "Exp - 7"
                r"Years?\s+of\s+Experience\s*[:\-]\s*([^\n]+)",
                r"Minimum\s+Experience\s*[:\-]\s*([^\n]+)",
            ]
            
            for pattern in exp_patterns:
                m = re.search(pattern, full_text, re.IGNORECASE)
                if m:
                    exp_text = m.group(1).strip()
                    # For specific patterns with years, normalize using _extract_experience
                    if "Years?" in pattern:
                        exp = _extract_experience(exp_text)
                        if exp:
                            job["experience"] = exp
                            logger.debug(f"Extracted experience using pattern '{pattern}': {job['experience']}")
                            break
                    # If pattern directly captured digits, normalize it
                    elif pattern in [r"Job\s+Description\s*-\s*Exp\s*-\s*(\d+\+)", r"Exp\s*-\s*(\d+\+)", r"Exp\s*-\s*(\d+)"]:
                        if not exp_text.endswith('+') and exp_text.isdigit():
                            exp_text = f"{exp_text}+"
                        job["experience"] = exp_text
                        logger.debug(f"Extracted experience using Wipro pattern: {job['experience']}")
                        break
                    else:
                        # Generic pattern - use _extract_experience to normalize
                        exp = _extract_experience(exp_text)
                        if exp:
                            job["experience"] = exp
                            logger.debug(f"Extracted experience: {exp}")
                            break
            else:
                # Try full text extraction
                exp = _extract_experience(full_text)
                if exp:
                    job["experience"] = exp

        # Extract other metadata (fallbacks from full text)
        if not job.get("posted_date"):
            m_date = re.search(r"(?:Posting Start Date|Posted Date|Date Posted|Published)\s*[:\-]\s*([^\n]+)", full_text, re.IGNORECASE)
            if m_date:
                job["posted_date"] = m_date.group(1).strip()

        if not job.get("job_type"):
            m_jt = re.search(r"(?:Employment\s*Type|Job\s*Type|Contract\s*Type)\s*[:\-]\s*([^\n]+)", full_text, re.IGNORECASE)
            if m_jt:
                job["job_type"] = m_jt.group(1).strip().rstrip('.,;')

        logger.debug(f"Enrichment complete for: {job.get('title')}")
        return job
    except Exception as e:
        logger.warning(f"Error enriching job {job.get('title')}: {e}")
        return job


class SeleniumSession:
    """
    Context manager for Selenium Chrome driver with headless options and retries.
    """

    def __init__(self) -> None:
        self.driver: Optional[webdriver.Chrome] = None

    def __enter__(self) -> webdriver.Chrome:
        self.driver = get_webdriver()
        return self.driver

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if self.driver:
                self.driver.quit()
        except Exception:
            pass

@retry(
    reraise=True,
    stop=stop_after_attempt(MAX_RETRIES),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    retry=retry_if_exception_type(WebDriverException),
)
def get_webdriver() -> webdriver.Chrome:
    options = Options()
    if HEADLESS:
        options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--remote-allow-origins=*")
    driver = webdriver.Chrome(options=options)
    driver.set_page_load_timeout(PAGELOAD_TIMEOUT)
    return driver

@retry(
    reraise=True,
    stop=stop_after_attempt(MAX_RETRIES),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    retry=retry_if_exception_type((WebDriverException, TimeoutException)),
)
def open_url(driver: webdriver.Chrome, url: str) -> None:
    driver.get(url)
    time.sleep(2)  # allow network idle a bit for dynamic content


def _accept_cookies(driver: webdriver.Chrome) -> None:
    """
    Try to accept cookies/popups on the current page.
    Uses multiple strategies: CSS selectors, XPath by text, and common IDs/classes.
    """
    try:
        # Wait a moment for popup to appear
        time.sleep(1.5)
        
        # Strategy 1: CSS selectors for common cookie accept buttons
        css_selectors = [
            "#onetrust-accept-btn-handler",
            "button[aria-label='Accept All Cookies']",
            "button[aria-label*='Accept']",
            "button[class*='accept']",
            "button[class*='cookie']",
            "button[id*='accept']",
            "#cookie-accept",
            ".cookie-accept",
            "button[id*='cookie-accept']",
            "button[class*='cookie-consent']",
            "#accept-all-cookies",
            ".accept-all-cookies",
            "button[data-testid*='accept']",
            "button[data-testid*='cookie']"
        ]
        
        for selector in css_selectors:
            try:
                btns = driver.find_elements(By.CSS_SELECTOR, selector)
                if btns:
                    for btn in btns:
                        if btn.is_displayed():
                            try:
                                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
                                time.sleep(0.3)
                                btn.click()
                                time.sleep(1)
                                logger = logging.getLogger("scraper")
                                logger.debug(f"Accepted cookies using CSS selector: {selector}")
                                return
                            except Exception:
                                # Try JavaScript click if regular click fails
                                try:
                                    driver.execute_script("arguments[0].click();", btn)
                                    time.sleep(1)
                                    logger = logging.getLogger("scraper")
                                    logger.debug(f"Accepted cookies using JS click with selector: {selector}")
                                    return
                                except Exception:
                                    continue
            except Exception:
                continue
        
        # Strategy 2: XPath by button text (for buttons like "Accept All Cookies", "Confirm My Choices")
        text_variants = [
            "Accept All Cookies",
            "Accept all cookies",
            "Accept All",
            "Accept",
            "I Accept",
            "Confirm My Choices",
            "Confirm",
            "Agree",
            "I Agree"
        ]
        
        for text in text_variants:
            try:
                # Try multiple XPath strategies:
                # 1. Direct text content (normalize-space removes extra whitespace)
                xpath_variants = [
                    f"//button[normalize-space(text())='{text}']",  # Exact match
                    f"//button[contains(normalize-space(text()), '{text}')]",  # Contains
                    f"//button[contains(translate(normalize-space(text()), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{text.lower()}')]",  # Case-insensitive
                    f"//button[.//text()[contains(., '{text}')]]",  # Text in any descendant
                    f"//button[contains(@aria-label, '{text}')]"  # In aria-label
                ]
                
                btns = []
                for xpath in xpath_variants:
                    try:
                        found = driver.find_elements(By.XPATH, xpath)
                        if found:
                            btns.extend(found)
                    except Exception:
                        continue
                
                if btns:
                    for btn in btns:
                        if btn.is_displayed():
                            try:
                                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
                                time.sleep(0.3)
                                btn.click()
                                time.sleep(1)
                                logger = logging.getLogger("scraper")
                                logger.debug(f"Accepted cookies using text: {text}")
                                return
                            except Exception:
                                try:
                                    driver.execute_script("arguments[0].click();", btn)
                                    time.sleep(1)
                                    logger = logging.getLogger("scraper")
                                    logger.debug(f"Accepted cookies using JS click with text: {text}")
                                    return
                                except Exception:
                                    continue
            except Exception:
                continue
        
        # Strategy 3: Try to close modal/popup by finding close button (X)
        try:
            close_buttons = driver.find_elements(By.CSS_SELECTOR, 
                "button[aria-label='Close'], "
                "button[aria-label*='close'], "
                ".modal-close, "
                ".close-button, "
                "[class*='close'][class*='button'], "
                "button.close"
            )
            # Also try XPath for close buttons
            close_xpath = driver.find_elements(By.XPATH, 
                "//button[contains(@aria-label, 'Close')] | "
                "//button[contains(@class, 'close')] | "
                "//button[text()='×'] | "
                "//button[text()='✕']"
            )
            close_buttons.extend(close_xpath)
            
            for btn in close_buttons:
                if btn.is_displayed():
                    try:
                        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
                        time.sleep(0.3)
                        btn.click()
                        time.sleep(1)
                        logger = logging.getLogger("scraper")
                        logger.debug("Closed cookie popup using close button")
                        return
                    except Exception:
                        continue
        except Exception:
            pass
            
    except Exception as e:
        logger = logging.getLogger("scraper")
        logger.debug(f"Cookie acceptance failed: {e}")
        pass


def try_fill_search_fields(driver: webdriver.Chrome, skills: str, location: Optional[str], experience: Optional[str]) -> None:
    """
    Heuristically find search inputs and trigger a search on the careers page when possible.
    Enhanced with Workday and generic portal selectors.
    """
    logger = logging.getLogger("scraper")
    logger.debug(f"Using generic fallback search - skills: '{skills}', location: '{location}'")
    
    try:
        # Enhanced selectors for Workday and other common portals
        possible_selectors = [
            # Workday specific
            "input[data-automation-id='searchInput']",
            "input[id*='input-']",
            "input[aria-label*='Search']",
            "input[placeholder*='Search']",
            "input[placeholder*='job']",
            "input[placeholder*='Keyword']",
            "input[name='keywords']",
            "input[name='keyword']",
            "input[name='q']",
            "input[id*='keyword']",
            "input[type='search']",
            "input[placeholder*='Role']",
            "input[placeholder*='Job']",
            # Generic
            "input[type='text'][placeholder*='Search']",
            ".search-input input",
            "#search input",
        ]
        
        location_selectors = [
            # Workday specific
            "input[data-automation-id='locationInput']",
            "input[aria-label*='Location']",
            "input[placeholder*='Location']",
            "input[name='location']",
            "input[id*='location']",
            # Generic
            "input[type='text'][placeholder*='Location']",
            ".location-input input",
        ]
        
        button_selectors = [
            # Workday specific
            "button[data-automation-id='search']",
            "button[aria-label*='Search']",
            "button[title*='Search']",
            # Generic
            "button[type='submit']",
            "button[id*='search']",
            "button[class*='search']",
            "input[type='submit']",
            "button[aria-label='Search']",
            ".search-button",
            "button:has(svg[aria-label*='Search'])",
            # Icon buttons
            "button svg[aria-label*='Search']",
            "button[class*='icon'][class*='search']",
        ]

        keyword_filled = False
        for sel in possible_selectors:
            try:
                elems = driver.find_elements(By.CSS_SELECTOR, sel)
                if elems:
                    for elem in elems:
                        if not elem.is_displayed():
                            continue
                        try:
                            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", elem)
                            time.sleep(0.3)
                            elem.clear()
                            time.sleep(0.3)
                            elem.send_keys(skills)
                            logger.debug(f"Filled keyword using generic selector: {sel}")
                            keyword_filled = True
                            break
                        except Exception:
                            continue
                    if keyword_filled:
                        break
            except Exception:
                continue

        location_filled = False
        if location:
            for sel in location_selectors:
                try:
                    elems = driver.find_elements(By.CSS_SELECTOR, sel)
                    if elems:
                        for elem in elems:
                            if not elem.is_displayed():
                                continue
                            try:
                                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", elem)
                                time.sleep(0.3)
                                elem.clear()
                                time.sleep(0.3)
                                elem.send_keys(location)
                                logger.debug(f"Filled location using generic selector: {sel}")
                                location_filled = True
                                break
                            except Exception:
                                continue
                        if location_filled:
                            break
                except Exception:
                    continue

        button_clicked = False
        for sel in button_selectors:
            try:
                elems = driver.find_elements(By.CSS_SELECTOR, sel)
                if elems:
                    for elem in elems:
                        if not elem.is_displayed():
                            continue
                        try:
                            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", elem)
                            time.sleep(0.3)
                            try:
                                elem.click()
                            except Exception:
                                driver.execute_script("arguments[0].click();", elem)
                            time.sleep(2)
                            logger.debug(f"Clicked search button using generic selector: {sel}")
                            button_clicked = True
                            break
                        except Exception:
                            continue
                    if button_clicked:
                        break
            except Exception:
                continue

        # Fallback: Press Enter if keyword was filled but button wasn't clicked
        if keyword_filled and not button_clicked:
            try:
                from selenium.webdriver.common.keys import Keys
                elems = driver.find_elements(By.CSS_SELECTOR, "input[type='text'], input[type='search']")
                if elems:
                    elems[0].send_keys(Keys.RETURN)
                    time.sleep(2)
                    logger.debug("Pressed Enter as fallback to trigger search")
            except Exception:
                pass

    except Exception as e:
        logger.debug(f"Error in generic search fallback: {e}")
        return

def try_fill_search_fields_dynamic(driver: webdriver.Chrome, skills: str, location: Optional[str], 
                                    keyword_selectors: List[str], location_selectors: List[str], 
                                    button_selectors: List[str]) -> None:
    """
    Fill search fields using provided dynamic selectors.
    Waits for elements to be visible and ready before interacting.
    """
    logger = logging.getLogger("scraper")
    logger.debug(f"Attempting to fill search fields - skills: '{skills}', location: '{location}'")
    
    try:
        # Fill keyword/skills field
        keyword_filled = False
        for sel in keyword_selectors:
            try:
                elems = driver.find_elements(By.CSS_SELECTOR, sel)
                if elems:
                    for elem in elems:
                        try:
                            # Wait for element to be visible and enabled
                            if not elem.is_displayed():
                                continue
                            # Scroll into view
                            driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", elem)
                            time.sleep(0.5)
                            # Clear and fill
                            elem.clear()
                            time.sleep(0.3)
                            elem.send_keys(skills)
                            logger.debug(f"Filled keyword field using selector: {sel}")
                            keyword_filled = True
                            break
                        except Exception as e:
                            logger.debug(f"Failed to fill keyword field with selector {sel}: {e}")
                            continue
                    if keyword_filled:
                        break
            except Exception as e:
                logger.debug(f"Error with keyword selector {sel}: {e}")
                continue

        if not keyword_filled and skills:
            logger.warning(f"Could not fill keyword field with any provided selectors: {keyword_selectors}")

        # Fill location field
        location_filled = False
        if location:
            for sel in location_selectors:
                try:
                    elems = driver.find_elements(By.CSS_SELECTOR, sel)
                    if elems:
                        for elem in elems:
                            try:
                                if not elem.is_displayed():
                                    continue
                                driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", elem)
                                time.sleep(0.5)
                                elem.clear()
                                time.sleep(0.3)
                                elem.send_keys(location)
                                logger.debug(f"Filled location field using selector: {sel}")
                                location_filled = True
                                break
                            except Exception as e:
                                logger.debug(f"Failed to fill location field with selector {sel}: {e}")
                                continue
                        if location_filled:
                            break
                except Exception as e:
                    logger.debug(f"Error with location selector {sel}: {e}")
                    continue

            if not location_filled:
                logger.warning(f"Could not fill location field with any provided selectors: {location_selectors}")

        # Click search button
        button_clicked = False
        for sel in button_selectors:
            try:
                elems = driver.find_elements(By.CSS_SELECTOR, sel)
                if elems:
                    for elem in elems:
                        try:
                            if not elem.is_displayed():
                                continue
                            driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", elem)
                            time.sleep(0.5)
                            # Try regular click first
                            try:
                                elem.click()
                            except Exception:
                                # Fallback to JavaScript click
                                driver.execute_script("arguments[0].click();", elem)
                            time.sleep(2)  # Wait for search results to load
                            logger.debug(f"Clicked search button using selector: {sel}")
                            button_clicked = True
                            break
                        except Exception as e:
                            logger.debug(f"Failed to click search button with selector {sel}: {e}")
                            continue
                    if button_clicked:
                        break
            except Exception as e:
                logger.debug(f"Error with button selector {sel}: {e}")
                continue

        if not button_clicked:
            logger.warning(f"Could not click search button with any provided selectors: {button_selectors}")
            # Try pressing Enter on the keyword field as fallback
            if keyword_filled:
                try:
                    from selenium.webdriver.common.keys import Keys
                    elems = driver.find_elements(By.CSS_SELECTOR, keyword_selectors[0] if keyword_selectors else "input[type='text']")
                    if elems:
                        elems[0].send_keys(Keys.RETURN)
                        time.sleep(2)
                        logger.debug("Pressed Enter as fallback to trigger search")
                        button_clicked = True
                except Exception as e:
                    logger.debug(f"Failed to press Enter: {e}")

    except Exception as e:
        logger.error(f"Error in try_fill_search_fields_dynamic: {e}")
        return

## (removed duplicate detect_platform with html parameter; single URL-based version exists below)


def _is_generic_or_noise(title: Optional[str]) -> bool:
    if not title:
        return True
    t = title.strip().lower()
    if t in GENERIC_TITLES:
        return True
    if any(bad in t for bad in ["policy", "terms", "privacy", "cookie"]):
        return True
    if len(t) < 3:
        return True
    return False


def _match_filters(job: Dict[str, Optional[str]], skills: str, location: Optional[str], experience: Optional[str], strict_skills: bool = False) -> bool:
    t = (job.get("title") or "").lower()
    d = (job.get("description") or "").lower()
    l = (job.get("location") or "").lower()
    u = (job.get("job_url") or "").lower()

    # Skills: by default non-strict (many portals already filtered by the search box); enable strict via flag
    if strict_skills and skills:
        tokens = [s.strip().lower() for s in skills.split(",") if s.strip()]
        if tokens and not any(tok in t or tok in d or tok in u for tok in tokens):
            return False

    if location:
        loc = location.strip().lower()
        # Only enforce when a job location string exists; if unknown, allow through
        if l and loc not in l and loc not in d and loc not in u:
            return False

    return True


def parse_workday(html: str, base_url: str) -> List[Dict[str, Optional[str]]]:
    soup = BeautifulSoup(html, "html.parser")
    jobs: List[Dict[str, Optional[str]]] = []
    # Primary selector
    for a in soup.select("a[data-automation-id='jobTitle'], a[href*='/job/']"):
        title = a.get_text(strip=True)
        if _is_generic_or_noise(title):
            continue
        href = a.get("href")
        if not href:
            continue
        # Require detail page pattern for Workday
        if "/job/" not in href:
            continue
        job_url = href if href.startswith("http") else base_url.rstrip("/") + ("" if href.startswith("/") else "/") + href
        if any(bad in job_url.lower() for bad in NON_JOB_URL_SUBSTRINGS):
            continue
        jobs.append({
            "title": title,
            "location": None,
            "posted_date": None,
            "job_type": None,
            "description": None,
            "job_url": job_url,
        })
    return jobs


def parse_successfactors(html: str, base_url: str) -> List[Dict[str, Optional[str]]]:
    soup = BeautifulSoup(html, "html.parser")
    jobs: List[Dict[str, Optional[str]]] = []
    # Common SF selectors
    for row in soup.select(".jobs-list, .jobResults, .job-list, .jobresults"):
        for a in row.select("a[href*='job']"):
            title = a.get_text(strip=True)
            if _is_generic_or_noise(title):
                continue
            href = a.get("href")
            job_url = href if (href and href.startswith("http")) else base_url
            jobs.append({"title": title, "location": None, "posted_date": None, "job_type": None, "description": None, "job_url": job_url})
    # Fallback simple links
    if not jobs:
        for a in soup.select("a[href*='job']"):
            t = a.get_text(strip=True)
            if _is_generic_or_noise(t):
                continue
            href = a.get("href")
            job_url = href if (href and href.startswith("http")) else base_url
            jobs.append({"title": t, "location": None, "posted_date": None, "job_type": None, "description": None, "job_url": job_url})
    return jobs


def parse_smartrecruiters(html: str, base_url: str) -> List[Dict[str, Optional[str]]]:
    soup = BeautifulSoup(html, "html.parser")
    jobs: List[Dict[str, Optional[str]]] = []
    for card in soup.select("div[class*='job'], div.sr-job-listing"):
        a = card.find("a", href=True)
        if not a:
            continue
        title = a.get_text(strip=True)
        if _is_generic_or_noise(title):
            continue
        href = a.get("href")
        location = None
        loc = card.find("li", class_=lambda c: c and "location" in c) or card.find("span", class_=lambda c: c and "location" in c)
        if loc:
            location = loc.get_text(strip=True)
        job_url = href if (href and href.startswith("http")) else base_url
        if title:
            jobs.append({"title": title, "location": location, "posted_date": None, "job_type": None, "description": None, "job_url": job_url})
    return jobs


def extract_jobs_from_html(html: str, base_url: Optional[str] = None) -> List[Dict[str, Optional[str]]]:
    soup = BeautifulSoup(html, "html.parser")
    jobs: List[Dict[str, Optional[str]]] = []

    card_selectors = [
        "[data-testid*='job']", "[class*='job']", "li", "article", "div",
    ]

    seen_titles = set()

    for sel in card_selectors:
        for node in soup.select(sel):
            text = node.get_text(" ", strip=True)
            if not text:
                continue
            title_tag = node.find(["h1", "h2", "h3", "a"], string=True)
            title = title_tag.get_text(strip=True) if title_tag else None
            if _is_generic_or_noise(title):
                continue

            if title in seen_titles:
                continue
            seen_titles.add(title)

            location = None
            for loc_hint in ["Location", "location", "LOC", "City"]:
                if loc_hint in text and len(text) < 1200:
                    location = location or _extract_after_keyword(text, loc_hint)

            description = text if text and len(text) < 4000 else text[:4000]

            link = None
            a = node.find("a", href=True)
            if a:
                href = a.get("href")
                if href and href.startswith("http"):
                    link = href
                elif href and base_url:
                    if href.startswith("/"):
                        base = base_url.rstrip("/")
                        link = base + href
                    else:
                        link = base_url.rstrip("/") + "/" + href

            jobs.append({
                "title": title,
                "location": location,
                "posted_date": None,
                "job_type": None,
                "description": description,
                "job_url": link,
            })

        if jobs:
            break

    return jobs


def _extract_after_keyword(text: str, keyword: str) -> Optional[str]:
    lower = text.lower()
    idx = lower.find(keyword.lower())
    if idx == -1:
        return None
    tail = text[idx: idx + 120]
    parts = tail.split(":", 1)
    if len(parts) == 2:
        return parts[1].strip().split(" ")[:10][0]
    return None


def _paginate_click_next(driver: webdriver.Chrome) -> bool:
    # Try common next/selectors for pagination; return True if moved to next page
    next_selectors = [
        "a[aria-label='Next']", "button[aria-label='Next']", "a.next", "button.next",
        "a[title='Next']", "button[title='Next']", "li.next a", "li.pagination-next a",
    ]
    for sel in next_selectors:
        elems = driver.find_elements(By.CSS_SELECTOR, sel)
        if elems:
            try:
                driver.execute_script("arguments[0].scrollIntoView(true);", elems[0])
                elems[0].click()
                time.sleep(2)
                return True
            except Exception:
                continue
    return False

# ---------------- Platform detection -----------------

def detect_platform(url: str) -> str:
    u = url.lower()
    if "myworkdayjobs" in u or "careers.wipro.com/search" in u or "workday" in u:
        return "workday"
    if "careers.cognizant.com" in u:
        return "cognizant"
    if "capgemini.com/careers" in u or "capgemini.com/join-capgemini/job-search" in u:
        return "capgemini"
    if "successfactors" in u or "performancemanager" in u or "jobs.sap" in u:
        return "successfactors"
    if "smartrecruiters" in u or "sr-careers" in u:
        return "smartrecruiters"
    return "generic"

# ---------------- Base portal + strategies -----------------

class DynamicPortal:
    """
    Fully dynamic portal that uses selectors from database.
    No hardcoded logic - everything driven by selectors.
    """
    def __init__(self, driver: webdriver.Chrome, selectors_config: Optional[Dict[str, Any]] = None) -> None:
        self.driver = driver
        self.search_selectors = selectors_config.get('search_selectors', {}) if selectors_config else {}
        self.job_selectors = selectors_config.get('job_selectors', {}) if selectors_config else {}
        logger = logging.getLogger("scraper")
        logger.debug(f"DynamicPortal initialized with search_selectors: {bool(self.search_selectors)}, job_selectors: {bool(self.job_selectors)}")

    def open(self, url: str) -> None:
        self.driver.get(url)
        time.sleep(2)
        # Try to accept cookies
        _accept_cookies(self.driver)

    def search(self, skills: str, location: Optional[str]) -> None:
        # Use dynamic selectors from database
        keyword_selectors = self.search_selectors.get('keyword_input', [])
        location_selectors = self.search_selectors.get('location_input', [])
        button_selectors = self.search_selectors.get('search_button', [])
        
        if keyword_selectors or button_selectors:
            try_fill_search_fields_dynamic(self.driver, skills, location, keyword_selectors, location_selectors, button_selectors)
        else:
            # Fallback to default generic search if no selectors provided
            try_fill_search_fields(self.driver, skills=skills, location=location, experience=None)

    def list_jobs_on_page(self, base_url: str) -> List[Dict[str, Optional[str]]]:
        """Extract jobs using dynamic job_selectors from database."""
        # Scroll to trigger lazy loading
        try:
            for _ in range(3):
                self.driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                time.sleep(0.8)
            self.driver.execute_script("window.scrollTo(0, 0);")
            time.sleep(0.5)
        except Exception:
            pass
        
        soup = BeautifulSoup(self.driver.page_source, "html.parser")
        jobs: List[Dict[str, Optional[str]]] = []
        seen_urls = set()
        
        # Use job_selectors from database
        job_link_selectors = self.job_selectors.get('job_links', [])
        if not job_link_selectors:
            # Fallback to default generic selectors
            job_link_selectors = [
                'a[href*="/job/"]',
                'a[href*="/jobs/"]',
                '.job-title a',
                'a[class*="job"]'
            ]
        
        for selector in job_link_selectors:
            for a in soup.select(selector):
                href = a.get("href")
                if not href or href.startswith(("javascript:", "#")):
                    continue
                
                # Use proper URL joining to handle relative paths correctly
                import urllib.parse as up
                if href.startswith("http"):
                    job_url = href
                else:
                    # Use urljoin for proper URL joining (handles relative paths, query params, etc.)
                    job_url = up.urljoin(base_url, href)
                
                # Fix malformed Capgemini URLs (remove /job-search/ from middle of URL)
                # Pattern: /job-search/?size=15/jobs/... -> /jobs/...
                if "capgemini.com" in job_url.lower() and "/job-search/" in job_url and "/jobs/" in job_url:
                    # Extract the /jobs/... part
                    jobs_idx = job_url.find("/jobs/")
                    if jobs_idx > 0:
                        # Keep base domain and /jobs/... part
                        base_parts = up.urlparse(job_url)
                        # Reconstruct with just /jobs/... path
                        job_url = f"{base_parts.scheme}://{base_parts.netloc}/careers/join-capgemini/jobs/{job_url[jobs_idx + len('/jobs/'):]}"
                        # Remove any query params that got mixed in
                        if "?size=" in job_url:
                            job_url = job_url.split("?size=")[0]
                
                if job_url in seen_urls:
                    continue
                if any(b in job_url.lower() for b in NON_JOB_URL_SUBSTRINGS):
                    continue
                seen_urls.add(job_url)
                
                # Extract title intelligently - handle table layouts like Capgemini
                title = None
                
                # Try to find title from parent table row (for table-based layouts)
                row = a.find_parent("tr")
                if row:
                    cells = row.find_all("td")
                    if cells and len(cells) >= 1:
                        # Get text from first cell only (job title column)
                        first_cell_text = cells[0].get_text(strip=True, separator=" ")
                        logger = logging.getLogger("scraper")
                        logger.debug(f"Raw first cell text: {first_cell_text[:100]}")
                        
                        # Remove "Job name" prefix if present
                        first_cell_text = re.sub(r"^Job\s+name\s*", "", first_cell_text, flags=re.IGNORECASE).strip()
                        
                        # Stop at keywords that indicate next column
                        stop_keywords = [
                            "Country", "Location", "Experience level", "Contract Type", 
                            "Business Unit", "Professional communities", "Brand", "Department"
                        ]
                        
                        title = first_cell_text
                        for keyword in stop_keywords:
                            idx = title.find(keyword)
                            if idx > 0:
                                title = title[:idx].strip()
                                logger.debug(f"Stopped at keyword '{keyword}', title now: {title[:50]}")
                                break
                        
                        # Additional cleaning
                        title = re.sub(r"\s+(Country|Location|Experience\s+level|Contract\s+Type|Business\s+Unit|Professional\s+communities|Brand|Department).*$", "", title, flags=re.IGNORECASE).strip()
                        
                        # If still too long, take first reasonable portion
                        words = title.split()
                        if len(words) > 10:
                            title = " ".join(words[:6]).strip()
                        
                        if len(title) > 120:
                            title = title[:120].rsplit(" ", 1)[0].strip()
                        
                        logger.debug(f"Final cleaned title: {title[:50]}")
                
                # If no title from table, get from link text
                if not title:
                    title = a.get_text(strip=True)
                    logger = logging.getLogger("scraper")
                    logger.debug(f"Title from link text: {title[:50]}")
                
                # Clean title
                if not title or _is_generic_or_noise(title):
                    continue
                
                jobs.append({"title": title, "job_url": job_url})
                
                if len(jobs) >= 50:  # Limit per page
                    break
            
            if jobs:
                break
        
        return jobs

    def next_page(self) -> bool:
        # Try common pagination selectors
        next_selectors = [
            "button[aria-label='Next']", "a[aria-label='Next']", "li.next a",
            "a.pagination-next", ".next-page", "button.pagination-next"
        ]
        
        for sel in next_selectors:
            try:
                el = self.driver.find_element(By.CSS_SELECTOR, sel)
                if el and el.is_enabled():
                    el.click()
                    time.sleep(2)
                    return True
            except Exception:
                continue
        
        return False

# ---------------- scrape_company_jobs refactor -----------------

def _get_portal(driver: webdriver.Chrome, url: str, selectors_config: Optional[Dict[str, Any]] = None) -> DynamicPortal:
    """
    Return a DynamicPortal instance that uses selectors from database.
    All hardcoded portal logic has been removed.
    """
    return DynamicPortal(driver, selectors_config)

# ---------------- Strict matching + cleaners -----------------

def _clean_skills_string(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return raw
    # split on commas/newlines and remove very short or punctuation-only tokens
    tokens = [t.strip() for t in re.split(r",|\n|;", raw) if t.strip()]
    tokens = [t for t in tokens if len(re.sub(r"[^A-Za-z0-9+#./&\- ]", "", t)) >= 2 and re.search(r"[A-Za-z0-9]", t)]
    if not tokens:
        return None
    # de-dup preserving order
    seen = set(); out = []
    for t in tokens:
        tl = t.lower()
        if tl in seen: continue
        seen.add(tl); out.append(t)
    return ", ".join(out)[:1000]

def _strict_match(job: Dict[str, Optional[str]], skills: str, location: Optional[str]) -> bool:
    title = (job.get("title") or "").lower()
    desc = (job.get("description") or "").lower()
    skl  = (job.get("skills") or "").lower()
    locj = (job.get("location") or "").lower()

    # skills must match at least one token in title/desc/parsed skills
    if skills:
        tokens = [s.strip().lower() for s in skills.split(",") if s.strip()]
        if tokens and not any(tok in title or tok in desc or tok in skl for tok in tokens):
            return False
    # location, if provided and we have a job location, must be contained
    if location:
        loc = location.strip().lower()
        if locj and loc not in locj and loc not in desc:
            return False
    return True

# ---------------- scrape_company_jobs: post-filter + clean skills/location -----------------

def scrape_company_jobs(company: str, url: str, skills: str, location: Optional[str], experience: Optional[str], 
                        selectors_config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Optional[str]]]:
    """
    Opens the careers page, uses platform strategy to search, paginates, enriches detail, and applies strict filters.
    Returns a list of dicts with keys: title, location, posted_date, job_type, description, job_url
    """
    def _run_once() -> List[Dict[str, Optional[str]]]:
        results: List[Dict[str, Optional[str]]] = []
        # Iterate pages
        for _ in range(MAX_PAGES_PER_SITE):
            page_jobs = portal.list_jobs_on_page(url)
            logger = logging.getLogger("scraper")
            if page_jobs:
                logger.debug(f"[{company}] Extracted {len(page_jobs)} jobs from page")
                page_jobs = [j for j in page_jobs if not _is_generic_or_noise(j.get("title"))]
                logger.debug(f"[{company}] After filtering noise: {len(page_jobs)} jobs")
                results.extend(page_jobs)
            else:
                break
            if not portal.next_page():
                break
        # Deduplicate and enrich
        seen: set[str] = set()
        enriched: List[Dict[str, Optional[str]]] = []
        total_found = len(results)
        logger = logging.getLogger("scraper")
        logger.info(f"[{company}] Found {total_found} job listings from {MAX_PAGES_PER_SITE} pages")
        logger.info(f"[{company}] Enriching jobs from detail pages (limit: {MAX_ENRICH_JOBS if MAX_ENRICH_JOBS > 0 else 'all'})")
        for idx, j in enumerate(results):
            key = f"{company}|{(j.get('title') or '').strip()}|{(j.get('job_url') or '').strip()}"
            if key in seen:
                continue
            seen.add(key)
            # Enrich from detail page if within limit (0 = enrich all)
            should_enrich = MAX_ENRICH_JOBS == 0 or idx < MAX_ENRICH_JOBS
            if should_enrich:
                logger.info(f"[{company}] Enriching job {idx + 1}/{total_found}: {j.get('title')}")
                # Pass job_selectors to enrichment function
                job_selectors_from_config = selectors_config.get('job_selectors', {}) if selectors_config else None
                ej = _enrich_from_detail_page(driver, j, job_selectors_from_config)
            else:
                logger.debug(f"[{company}] Skipping enrichment for job {idx + 1} (limit reached)")
                ej = j
            # Clean skills - remove prefixes and marketing text
            raw_skills = ej.get("skills", "")
            if raw_skills:
                # Remove common prefixes
                raw_skills = re.sub(r"^(Primary\s+skills?|Must\s+have\s+skills?|Skills?|Key\s+Skills?)\s*:?\s*", "", raw_skills, flags=re.IGNORECASE)
                # Split and clean each skill
                skills_list = [s.strip() for s in raw_skills.split(",")]
                cleaned_skills_list = []
                skip_phrases = {
                    "primary skills", "must have", "key skills", "capgemini", "when you join",
                    "interview tips", "to help you bring out", "its deep industry", "its strong",
                    "its strong over", "more than", "us and help", "the way you", "this role",
                    "flexible work", "save saved", "strengths from strategy", "top-ups", "us",
                    "apply", "js\napply", "ns\napply", "java\napply", "a team-oriented environment",
                    "nd nosql", "at least", "computer science or related field", "no academic gaps"
                }
                for skill in skills_list:
                    skill_clean = skill.strip()
                    if skill_clean and len(skill_clean) > 1:
                        skill_lower = skill_clean.lower()
                        # Skip if it's a marketing phrase
                        should_skip = False
                        for phrase in skip_phrases:
                            if phrase in skill_lower:
                                should_skip = True
                                break
                        # Skip if too long (likely not a skill name)
                        if len(skill_clean) > 50:
                            should_skip = True
                        if not should_skip:
                            cleaned_skills_list.append(skill_clean)
                ej["skills"] = ", ".join(cleaned_skills_list)[:1000] if cleaned_skills_list else None
            else:
                ej["skills"] = None
            
            # Clean location - remove extra text
            current_location = ej.get("location", "").strip()
            if current_location:
                # Remove common prefixes/suffixes
                location = re.sub(r"^.*?(?:Save\s+Saved|Save)\s*", "", current_location, flags=re.IGNORECASE)
                location = re.sub(r"\s*(?:Save\s+Saved|Save|Apply\s+now).*$", "", location, flags=re.IGNORECASE)
                # Remove job title if it appears before location
                # Pattern: "Job Title Save Saved Location" -> "Location"
                location = re.sub(r"^[A-Z][a-zA-Z\s]{10,}?(?:Save\s+Saved|Save)\s+", "", location, flags=re.IGNORECASE)
                # Remove invalid single words that are likely not locations
                # Expanded invalid locations list (defined outside if/else for scope)
                invalid_locations = {"using", "specific", "python", "java", "react", "angular", "spring", "frameworks",
                                    "services", "microservices", "applications", "tools", "technologies", "platform",
                                    "development", "testing", "api", "rest", "databases", "sql", "nosql", "devops",
                                    "cloud", "aws", "azure", "gcp", "skills", "javascript", "html", "css", "node",
                                    "typescript", "docker", "kubernetes", "jenkins", "git", "github"}
                
                location_parts = location.split(",")
                if len(location_parts) == 1:
                    single_word = location.strip()
                    if single_word.lower() in invalid_locations or len(single_word) < 3:
                        location = None
                    else:
                        # Check if single word is a valid location
                        location_lower = single_word.lower()
                        valid_location_keywords = ["bangalore", "hyderabad", "mumbai", "pune", "chennai", "delhi", "kolkata", 
                                                   "india", "karnataka", "maharashtra", "telangana", "tamil nadu", "gurgaon",
                                                   "noida", "bengaluru", "whitefield", "tech park", "divyasree", "madras"]
                        if any(kw in location_lower for kw in valid_location_keywords):
                            location = single_word
                        else:
                            location = None
                else:
                    # Multiple parts - clean and validate
                    cleaned_parts = []
                    for p in location_parts:
                        p_clean = p.strip()
                        if p_clean and p_clean.lower() not in invalid_locations:
                            cleaned_parts.append(p_clean)
                    location = ", ".join(cleaned_parts) if cleaned_parts else None
                
                location = location.strip() if location else None
                # Final validation - only keep if it looks like a valid location
                if location:
                    location_lower = location.lower()
                    valid_location_keywords = ["bangalore", "hyderabad", "mumbai", "pune", "chennai", "delhi", "kolkata", 
                                               "india", "karnataka", "maharashtra", "telangana", "tamil nadu", "gurgaon",
                                               "noida", "bengaluru", "whitefield", "tech park", "divyasree", "madras"]
                    # Check if contains valid keywords or has proper comma-separated format
                    if any(kw in location_lower for kw in valid_location_keywords):
                        ej["location"] = location
                    elif "," in location and len(location) > 5:
                        # Likely a valid location if it has comma and is substantial
                        ej["location"] = location
                    else:
                        ej["location"] = None
                else:
                    ej["location"] = None
            
            # Final location extraction - try from description if still missing
            if not ej.get("location") or ej.get("location", "").lower() in ["job", "job name", "country", "using", "specific"]:
                desc = ej.get("description", "")
                if desc:
                    # Try multiple location patterns in description
                    loc_patterns = [
                        r"Location\s*[:\-]\s*([^\n]+)",
                        r"Location\s*:\s*([^\n]+)",
                        r"^([A-Z][a-z]+(?:\s+\([^)]+\))?)\s*\n",  # First line often has location
                        r"([A-Z][a-z]+(?:\s+\([^)]+\))?)\s*\n\s*[A-Z]",  # Location before job title
                    ]
                    for pattern in loc_patterns:
                        try:
                            m = re.search(pattern, desc, re.MULTILINE | re.IGNORECASE)
                            if m and m.groups():
                                loc = m.group(1).strip()
                                # Clean location
                                loc = re.sub(r"\s*\([^)]+\)", "", loc)  # Remove parentheses like "(ex Madras)"
                                loc = loc.rstrip(".,;")
                                if loc and len(loc) < 100 and loc.lower() not in ["job", "job name", "apply", "now"]:
                                    # Validate it's a real location
                                    invalid_locations_desc = {"using", "specific", "frameworks", "services", "python", "java", "react", "angular"}
                                    if loc.lower() not in invalid_locations_desc:
                                        ej["location"] = loc
                                        logger.debug(f"Extracted location from description: {ej['location']}")
                                        break
                        except (IndexError, AttributeError) as e:
                            logger.debug(f"Regex group error in location extraction: {e}")
                            continue
                    
                    # Last resort: try City, State pattern
                    if not ej.get("location"):
                        try:
                            m = re.search(r"\b([A-Z][a-z]+),\s*([A-Z][a-z]+)\b", desc)
                            if m and len(m.groups()) >= 2:
                                ej["location"] = f"{m.group(1)}, {m.group(2)}"
                        except (IndexError, AttributeError) as e:
                            logger.debug(f"Regex group error in City, State extraction: {e}")
            
            # Only apply strict filtering if EXTRACT_ALL_JOBS is False
            if not EXTRACT_ALL_JOBS:
                if _strict_match(ej, skills, location):
                    enriched.append(ej)
                else:
                    logger.debug(f"[{company}] Filtered out job: {ej.get('title')} - didn't match filters")
            else:
                # Extract all jobs when EXTRACT_ALL_JOBS is True
                enriched.append(ej)
        
        logger.info(f"[{company}] Returning {len(enriched)} enriched jobs after filtering")
        return enriched

    with SeleniumSession() as driver:
        portal = _get_portal(driver, url, selectors_config)
        portal.open(url)
        portal.search(skills, location)
        enriched = _run_once()
        return enriched
