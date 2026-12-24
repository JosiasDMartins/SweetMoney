"""Structured, role-filtered What's New tutorials per SweetMoney release (v1.9.0+).

Every new SweetMoney release MUST add an entry at the top of WHATS_NEW_RELEASES
explaining what changed in simple, friendly language for end users (EN + PT-BR).
"""

from django.utils.translation import gettext_lazy as _

from .version_utils import Version

_PATH_STYLES = {
    'neutral': 'bg-white dark:bg-gray-800 text-slate-700 dark:text-slate-200 border border-gray-200 dark:border-gray-600',
    'amber': 'bg-amber-100 text-amber-800 dark:bg-amber-900/50 dark:text-amber-200 border border-amber-200 dark:border-amber-700',
    'green': 'bg-green-100 text-green-700 dark:bg-green-900/40 dark:text-green-300 border border-green-600',
    'primary': 'bg-primary/10 text-primary border border-primary/30',
    'blue': 'bg-blue-100 text-blue-800 dark:bg-blue-900/50 dark:text-blue-200 border border-blue-200 dark:border-blue-700',
}

WHATS_NEW_RELEASES = [
    {
        'version': '1.9.0',
        'release_date': '2026-12-20',
        'title': _("What's New in SweetMoney 1.9.0"),
        'subtitle': _("Smarter installments, credit card matching, experimental Amazon sync, and this mobile-friendly guide."),
        'slides': [
            {
                'id': 'finite-recurrences',
                'icon': 'event_repeat',
                'badge': _('New'),
                'badge_style': 'bg-blue-100 text-blue-800 dark:bg-blue-900/50 dark:text-blue-200',
                'roles': ['ADMIN', 'PARENT', 'CHILD'],
                'title': _('Installments & Limited Recurring Expenses'),
                'summary': _('Now you can tell SweetMoney exactly how many times a recurring expense or credit card installment should repeat.'),
                'visual_path': [
                    {'icon': 'dashboard', 'label': _('Dashboard'), 'style': 'neutral'},
                    {'icon': 'folder_open', 'label': _('Flow Group or Card'), 'style': 'neutral'},
                    {'icon': 'event_repeat', 'label': _('Recurring icon'), 'style': 'blue'},
                    {'icon': 'pin', 'label': _('Set 0 or N installments'), 'style': 'primary'},
                ],
                'steps': [
                    _('Open any Flow Group or Credit Card bill and click the blue Recurring icon on an item.'),
                    _('Leave the count as 0 for indefinite bills (like rent or streaming).'),
                    _('Type a number like 10 for a 10-month installment plan — SweetMoney counts the current month and stops automatically after 10/10.'),
                ],
                'tip': _('Tap the little "1/10" badge next to the recurring button at any time to adjust the total number of installments.'),
            },
            {
                'id': 'card-identifiers',
                'icon': 'credit_card',
                'badge': _('New'),
                'badge_style': 'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/50 dark:text-emerald-200',
                'roles': ['ADMIN', 'PARENT'],
                'title': _('Identify Your Credit Cards'),
                'summary': _('You can now save the brand and last 4 digits on each credit card so imported purchases match the right bill automatically.'),
                'visual_path': [
                    {'icon': 'dashboard', 'label': _('Dashboard'), 'style': 'neutral'},
                    {'icon': 'credit_card', 'label': _('Credit Card → Edit'), 'style': 'neutral'},
                    {'icon': 'badge', 'label': _('Brand + Last 4 Digits'), 'style': 'green'},
                ],
                'steps': [
                    _('Click Edit on any credit card in your Dashboard (or open the card bill page).'),
                    _('Choose the optional Card Brand (Visa, Mastercard, Amex, etc.).'),
                    _('Enter the optional Last 4 Digits shown on your card and save.'),
                ],
                'tip': _('These details carry over automatically to every future period.'),
            },
            {
                'id': 'amazon-experimental',
                'icon': 'shopping_bag',
                'badge': _('Experimental'),
                'badge_style': 'bg-amber-100 text-amber-800 dark:bg-amber-900/50 dark:text-amber-200',
                'roles': ['ADMIN', 'PARENT'],
                'title': _('Amazon Integration (Experimental)'),
                'summary': _('Connect Amazon Canada (CAD), US (USD), or Brazil (BRL) right inside SweetMoney to import purchases into your open credit card bills.'),
                'visual_path': [
                    {'icon': 'menu', 'label': _('Sidebar Menu'), 'style': 'neutral'},
                    {'icon': 'settings', 'label': _('Settings'), 'style': 'neutral'},
                    {'icon': 'shopping_bag', 'label': _('Amazon (Exp) Tab'), 'style': 'amber'},
                    {'icon': 'toggle_on', 'label': _('Enable Experimental Amazon'), 'style': 'green'},
                    {'icon': 'add_circle', 'label': _('Add Connection'), 'style': 'primary'},
                ],
                'visual_cards': [
                    {
                        'icon': 'dns',
                        'title': _('Runs Inside SweetMoney'),
                        'badge': _('Built-in'),
                        'badge_style': 'bg-blue-100 text-blue-800 dark:bg-blue-900/50 dark:text-blue-200',
                        'description': _('No browser extension is required — SweetMoney connects to Amazon directly from its server.'),
                    },
                    {
                        'icon': 'cookie',
                        'title': _('Two Ways to Sign In'),
                        'badge': _('Flexible'),
                        'badge_style': 'bg-amber-100 text-amber-800 dark:bg-amber-900/50 dark:text-amber-200',
                        'description': _('Sign in with Amazon email/password + 2FA, or paste browser session cookies if Amazon asks for a CAPTCHA.'),
                    },
                ],
                'steps': [
                    _('Go to Settings → Amazon and turn on "Enable Experimental Amazon".'),
                    _('Add your Amazon account and connect safely using browser cookies (recommended) or login credentials.'),
                    _('Purchases on open bills import automatically. Last closed bill items and conflicts wait inside each card\'s Amazon Pending Queue.'),
                ],
                'tip': _('Your Amazon cookies and credentials are encrypted and never included in JSON backups.'),
            },
            {
                'id': 'amazon-flowgroup',
                'icon': 'receipt_long',
                'badge': _('Experimental'),
                'badge_style': 'bg-amber-100 text-amber-800 dark:bg-amber-900/50 dark:text-amber-200',
                'roles': ['ADMIN', 'PARENT'],
                'title': _('New "Amazon" Flow Group'),
                'summary': _('Track debit Amazon purchases in your budget while reviewing all credit card Amazon spending in one place — without double-counting!'),
                'visual_path': [
                    {'icon': 'settings', 'label': _('Settings → Amazon (ON)'), 'style': 'amber'},
                    {'icon': 'dashboard', 'label': _('Dashboard'), 'style': 'neutral'},
                    {'icon': 'add_circle', 'label': _('Add Flow Group'), 'style': 'neutral'},
                    {'icon': 'check_box', 'label': _('Amazon (Experimental)'), 'style': 'green'},
                ],
                'visual_cards': [
                    {
                        'icon': 'account_balance_wallet',
                        'title': _('Top Table: Debit'),
                        'badge': _('Counts in Balance'),
                        'badge_style': 'bg-green-100 text-green-700 dark:bg-green-900/40 dark:text-green-300',
                        'description': _('Amazon debit purchases added here affect your period balance normally.'),
                    },
                    {
                        'icon': 'credit_card',
                        'title': _('Bottom Table: Credit Cards'),
                        'badge': _('Conference Only'),
                        'badge_style': 'bg-amber-100 text-amber-800 dark:bg-amber-900/50 dark:text-amber-200',
                        'description': _('Shows all Amazon card spending (Paid, Current, Next Period) without counting twice.'),
                    },
                ],
                'steps': [
                    _('Create or edit a Flow Group and check the "Amazon" box (one per currency and period).'),
                    _('The top table holds Amazon debit purchases and counts normally toward your balance.'),
                    _('The bottom table shows Amazon credit card purchases separated into Paid in This Period, Current Bill, and Next Period — for conference only.'),
                ],
                'tip': _('Credit card purchases are already counted through your Credit Card bills, so the conference table never affects your balance twice.'),
            },
            {
                'id': 'amazon-refunds',
                'icon': 'undo',
                'badge': _('Experimental'),
                'badge_style': 'bg-amber-100 text-amber-800 dark:bg-amber-900/50 dark:text-amber-200',
                'roles': ['ADMIN', 'PARENT'],
                'title': _('Easy Refunds & Cancellations'),
                'summary': _('Cancelled or returned an Amazon order? SweetMoney keeps your bill accurate automatically.'),
                'visual_path': [
                    {'icon': 'credit_card', 'label': _('Open Credit Card Bill'), 'style': 'neutral'},
                    {'icon': 'pending_actions', 'label': _('Amazon Pending Queue'), 'style': 'amber'},
                    {'icon': 'check_circle', 'label': _('Approve or Ignore'), 'style': 'green'},
                ],
                'steps': [
                    _('Full refunds on an open bill (or debit group) automatically remove the original purchase and stop future installment copies.'),
                    _('Partial refunds or refunds touching a closed/paid bill pause in the card\'s Amazon Pending Queue so you stay in control.'),
                ],
                'tip': _('You can always revisit this guide from the "What\'s New" link in the menu.'),
                'actions': [
                    {
                        'icon': 'settings',
                        'url_name': 'configuration',
                        'query': '?tab=amazon',
                        'label': _('Open Amazon Settings'),
                    },
                    {
                        'icon': 'add_circle',
                        'url_name': 'add_flow_group',
                        'label': _('Create Amazon Group'),
                    },
                ],
            },
        ],
    },
]


def get_latest_whats_new_version():
    if not WHATS_NEW_RELEASES:
        return '0.0.0'
    return WHATS_NEW_RELEASES[0]['version']


def _resolve_slide(slide):
    from django.urls import reverse, NoReverseMatch
    cta_url = ''
    cta_name = slide.get('cta_url_name')
    if cta_name:
        try:
            cta_url = reverse(cta_name) + (slide.get('cta_query') or '')
        except NoReverseMatch:
            cta_url = ''
    actions = []
    for act in slide.get('actions', []):
        url_name = act.get('url_name')
        if not url_name:
            continue
        try:
            resolved_url = reverse(url_name) + (act.get('query') or '')
        except NoReverseMatch:
            continue
        actions.append({
            'icon': act.get('icon', 'arrow_forward'),
            'url': resolved_url,
            'label': str(act.get('label', '')),
        })
    visual_path = [
        {
            'icon': node['icon'],
            'label': str(node['label']),
            'style': _PATH_STYLES.get(node.get('style', 'neutral'), _PATH_STYLES['neutral']),
        }
        for node in slide.get('visual_path', [])
    ]
    visual_cards = [
        {
            'icon': card['icon'],
            'title': str(card['title']),
            'badge': str(card['badge']),
            'badge_style': card['badge_style'],
            'description': str(card['description']),
        }
        for card in slide.get('visual_cards', [])
    ]
    return {
        'id': slide['id'],
        'icon': slide['icon'],
        'badge': str(slide['badge']),
        'badge_style': slide['badge_style'],
        'title': str(slide['title']),
        'summary': str(slide['summary']),
        'visual_path': visual_path,
        'visual_cards': visual_cards,
        'steps': [str(s) for s in slide.get('steps', [])],
        'tip': str(slide.get('tip', '')),
        'cta_url': cta_url,
        'cta_label': str(slide.get('cta_label', '')),
        'actions': actions,
    }


def get_release_for_user(version, role):
    """Return a resolved release dict filtered for the user's role, or None."""
    target_role = role or 'PARENT'
    for release in WHATS_NEW_RELEASES:
        if release['version'] == version:
            slides = [
                _resolve_slide(s)
                for s in release['slides']
                if target_role in s.get('roles', ['ADMIN', 'PARENT', 'CHILD'])
            ]
            return {
                'version': release['version'],
                'release_date': release['release_date'],
                'title': str(release['title']),
                'subtitle': str(release['subtitle']),
                'slides': slides,
            }
    return None


def get_all_releases_for_user(role):
    """Return all releases filtered for the user's role (newest first)."""
    releases = []
    for release in WHATS_NEW_RELEASES:
        resolved = get_release_for_user(release['version'], role)
        if resolved:
            releases.append(resolved)
    return releases


def user_has_unseen_whats_new(user):
    """True if an authenticated user has not yet dismissed the latest What's New version."""
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    latest_str = get_latest_whats_new_version()
    seen_str = (getattr(user, 'last_seen_whats_new_version', '') or '').strip()
    if not seen_str:
        return True
    try:
        return Version(seen_str) < Version(latest_str)
    except ValueError:
        return True
