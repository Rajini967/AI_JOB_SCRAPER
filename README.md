# AI Job Scraper API

A FastAPI-based web scraping application that extracts job listings from official career portals (Wipro, Cognizant, Capgemini, etc.) using Selenium and BeautifulSoup, with optional LLM-based normalization.

## Features

- **Database-Driven Scraping**: Configure job site selectors dynamically via database
- **Multi-Platform Support**: Works with Workday, generic portals, and custom job sites
- **Intelligent Extraction**: Extracts job title, description, location, skills, experience, posted date, and job type
- **LLM Integration**: Optional LLM-based normalization and validation of extracted data
- **Graceful Fallbacks**: Falls back to generic extraction when selectors don't match
- **Deduplication**: Automatically prevents duplicate job entries
- **RESTful API**: Clean FastAPI endpoints for job management

## Tech Stack

- **FastAPI**: Modern, fast web framework for building APIs
- **Selenium**: Browser automation for dynamic content
- **BeautifulSoup4**: HTML parsing and extraction
- **PostgreSQL**: Database for storing job sites configuration and job data
- **SQLAlchemy**: Async ORM for database operations
- **LLM (Ollama)**: Optional job description analysis and normalization

## Prerequisites

- Python 3.10+
- PostgreSQL 12+
- Google Chrome or Chromium browser
- ChromeDriver (automatically managed by Selenium 4.25.0+)
- (Optional) Ollama LLM server for job description normalization

## Installation

1. **Clone the repository**
   ```bash
   git clone <repository-url>
   cd FASTAPI
   ```

2. **Create virtual environment**
   ```bash
   python -m venv .venv
   .venv\Scripts\activate  # Windows
   # or
   source .venv/bin/activate  # Linux/Mac
   ```

3. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables**
   Create a `.env` file in the project root:
   ```env
   # Database Configuration
   DB_HOST=localhost
   DB_PORT=5432
   DB_NAME=your_database
   DB_USER=your_user
   DB_PASSWORD=your_password
   DB_SCHEMA=jobscarpper
   DB_CONNECT_TIMEOUT=5

   # LLM Configuration (Optional)
   LLM_URL=http://localhost:11434/api/generate
   LLM_MODEL=mistral:7b

   # Scraper Configuration
   SELENIUM_HEADLESS=true
   SCRAPER_MAX_RETRIES=5
   SCRAPER_PAGELOAD_TIMEOUT=50
   SCRAPER_MAX_PAGES=2
   EXTRACT_ALL_JOBS=true
   MAX_ENRICH_JOBS=200
   LOG_LEVEL=INFO
   ```

5. **Database Setup**
   - Create PostgreSQL database
   - Create schema: `CREATE SCHEMA IF NOT EXISTS jobscarpper;`
   - Tables will be created automatically via SQLAlchemy models

## Usage

### Start the Server

```bash
uvicorn app:app --reload --host 0.0.0.0 --port 8000
```

The API will be available at `http://localhost:8000`

### API Documentation

Interactive API documentation:
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

## API Endpoints

### Health Checks

- `GET /healthz` - Basic health check
- `GET /db/health` - Database connection health check

### Job Sites Management

- `GET /jobSites` - List all configured job sites
- `POST /jobSites` - Add or update job site configuration

**Example: Add Wipro job site**
```json
{
  "company": "Wipro",
  "url": "https://careers.wipro.com/search/",
  "platform_type": "workday",
  "search_selectors": {
    "keyword_input": ["input[data-testid='searchByKeywords']"],
    "location_input": [".location-input"],
    "search_button": ["button[type='submit']"]
  },
  "job_selectors": {
    "job_links": ["a[href*='/job/']"],
    "title": ["h1", ".job-title"],
    "description": [".job-description", "main"],
    "location": [".City", ".Location"],
    "skills": [".skills", "[data-testid*='skills']"],
    "experience": ["Experience"],
    "posted_date": [".posted-date", "Posting Start Date"],
    "job_type": [".job-type", "Employment Type"]
  }
}
```

### Jobs Management

- `GET /jobs` - List all jobs with pagination and filtering
  - Query parameters: `skip`, `limit`, `company`, `search`
- `GET /fetchJobs` - Scrape jobs from configured job sites
  - Query parameters: `company`, `skills`, `location`, `experience`
- `POST /insertJobs` - Manually insert job records
- `DELETE /jobs/{job_id}` - Delete a job by ID
- `POST /jobs/resequence` - Resequence job IDs to be consecutive

**Example: Fetch jobs from Wipro**
```
GET /fetchJobs?company=Wipro&skills=Java&location=Bangalore
```

## Configuration

### Job Site Selectors

The scraper uses database-driven selectors stored in the `job_sites` table. Each job site can have:

- **search_selectors**: CSS selectors for search form fields
  - `keyword_input`: Input field for skills/keywords
  - `location_input`: Input field for location
  - `search_button`: Submit/search button

- **job_selectors**: CSS selectors for job detail extraction
  - `job_links`: Selectors to find job listing links
  - `title`: Selectors for job title
  - `description`: Selectors for job description
  - `location`: Selectors for job location
  - `skills`: Selectors for required skills
  - `experience`: Selectors for experience requirements
  - `posted_date`: Selectors for posting date
  - `job_type`: Selectors for employment type

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `DB_HOST` | PostgreSQL host | `125.18.84.108` |
| `DB_PORT` | PostgreSQL port | `5432` |
| `DB_NAME` | Database name | `n8n` |
| `DB_USER` | Database user | `n8n` |
| `DB_PASSWORD` | Database password | (empty) |
| `DB_SCHEMA` | Database schema | `jobscarpper` |
| `SELENIUM_HEADLESS` | Run browser in headless mode | `true` |
| `SCRAPER_MAX_RETRIES` | Max retry attempts | `5` |
| `SCRAPER_MAX_PAGES` | Max pages to scrape per site | `2` |
| `MAX_ENRICH_JOBS` | Max jobs to enrich from detail pages (0 = all) | `200` |
| `LLM_URL` | LLM API endpoint | `http://125.18.84.108:11434/api/generate` |
| `LLM_MODEL` | LLM model name | `mistral:7b` |
| `LOG_LEVEL` | Logging level | `INFO` |

## Project Structure

```
FASTAPI/
├── app.py              # FastAPI application and endpoints
├── scraper.py          # Web scraping logic (Selenium + BeautifulSoup)
├── models.py           # SQLAlchemy database models
├── db.py               # Database connection and session management
├── llm.py              # LLM integration for job description analysis
├── requirements.txt    # Python dependencies
├── .env                # Environment variables (not in git)
└── README.md           # This file
```

## How It Works

1. **Job Site Configuration**: Job sites are configured in the `job_sites` table with search and job selectors
2. **Search Execution**: Scraper navigates to job site, fills search form, and submits
3. **Job Listing Extraction**: Extracts job links from search results page
4. **Detail Page Enrichment**: Visits each job detail page and extracts:
   - Title, Description, Location, Skills, Experience, Posted Date, Job Type
5. **LLM Normalization** (Optional): Sends description to LLM for validation/normalization
6. **Data Storage**: Stores extracted jobs in `jobs_data` table with deduplication

## Fallback Mechanisms

- If database selectors don't match, falls back to generic extraction patterns
- If LLM is unavailable, uses scraper-extracted data directly
- If specific selectors fail, tries alternative patterns and text matching

## Error Handling

- Automatic retries with exponential backoff
- Graceful degradation when components fail
- Comprehensive logging for debugging
- Database connection pooling with timeout handling

## Development

### Running Tests

```bash
# Install test dependencies
pip install pytest pytest-asyncio httpx

# Run tests
pytest
```

### Code Quality

```bash
# Format code
black .

# Lint code
flake8 .

# Type checking
mypy .
```

## Troubleshooting

### ChromeDriver Issues

Selenium 4.25.0+ automatically manages ChromeDriver. If you encounter issues:
- Ensure Chrome/Chromium is installed
- Check Chrome version: `chrome --version`
- Update Chrome if necessary

### Database Connection Issues

- Verify PostgreSQL is running
- Check database credentials in `.env`
- Ensure schema exists: `CREATE SCHEMA IF NOT EXISTS jobscarpper;`

### Scraping Issues

- Check logs for selector matching failures
- Verify job site selectors in database are correct
- Ensure target website is accessible
- Try increasing `SCRAPER_PAGELOAD_TIMEOUT` if pages load slowly

## License

[Specify your license here]

## Contributing

[Add contribution guidelines if applicable]

## Support

For issues and questions, please open an issue in the repository.

