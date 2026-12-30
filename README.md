<div align="center">
  <img src="finances/static/finances/images/logo.png" alt="SweetMoney Logo" width="200">
  <p><strong>A family-oriented personal finance management application</strong></p>
</div>

---

## Overview
SweetMoney is a Django-based web application designed to help families manage their finances collaboratively. The application organizes expenses, income, and investments into customizable flow groups, making it easy to track financial activity across different family members.

### DEMO Server

Now, you can try SweetMoney at our [Demo Server](https://demo.sweetmoney.ca):
- **Address:** demo.sweetmoney.ca

- Some functions are locked, like add/edit/delete users.
- Database will be deleted and recreated every night

Users:
- **Admin user**: admin
- **Parent**: Fred
- **Parent**: Wilma
- **Child**: Pebbles
- **Password** for all: MySweetMoney

### Key Features

- **Multi-Currency Support**: Track finances in your own currency with isolated currency silos
- **Flow Groups**: Organize expenses by categories, purposes, or family members
- **Credit Cards**: Billing-cycle tracking, Pay/Paid settlement, Next Bill rollover, and card identifiers
- **Shopping Lists**: Collaborative lists with clone draft mode and role-based access
- **Financial Simulation**: Test budgets and scenarios without affecting live data
- **Role-Based Access Control**: Three user roles (Admin, Parent, Child) with strict email login and admin elevation
- **Period-Based Tracking**: Monthly, bi-weekly, or weekly financial periods
- **Investment Tracking**: Monitor investments separately from regular cash flow
- **Bank Reconciliation**: Compare expected vs actual bank balances with tolerance settings
- **Notifications System**: Real-time in-app alerts and timezone-aware daily email digests
- **Multi-Family-Ready Backups**: Schema-safe Family JSON v3.0 backups with canonical SHA-256 checksums and full ID remapping
- **Dark Mode**: Full dark mode support for comfortable viewing
- **Progressive Web App**: Install on mobile/desktop devices for app-like experience
- **Non-Root Docker Deployment**: Configurable `PUID`/`PGID`, Nginx + multi-worker Daphne + unified Celery, and optional `ALLOW_WEB_UPDATES`
- **Auto-Updates**: Built-in OTA update system requiring admin privileges (and superuser on multi-family instances)

## Development Setup

### Prerequisites

- Python 3.12+ (Docker recommended for production)
- pip (Python package manager)

### Dependencies

Install dependencies from `requirements.txt`:

```bash
pip install -r requirements.txt
```

### Running Locally

1. Clone the repository
2. Create and activate a virtual environment, then install dependencies (`pip install -r requirements.txt`)
3. Apply migrations:
   ```bash
   python manage.py migrate
   ```
4. Start the development server:
   ```bash
   python manage.py runserver
   ```
5. Access the application at `http://localhost:8000` and complete the initial setup wizard

### Production Deployment

For production deployment (PostgreSQL + Redis + non-root Docker container), see the [Installation Guide](extras/DOC/WIKI/Installation%20Guide.md) and [Security Guide](extras/DOC/WIKI/SECURITY.md) in the Wiki.

---

<div align="center">
  <p>Made with ❤️ for families who want to take control of their finances</p>
</div>
