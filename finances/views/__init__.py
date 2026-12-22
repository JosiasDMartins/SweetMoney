"""
Views package initializer.

This __init__.py file imports all functions from their respective modules
so that the main 'views.py' file (in the app root) can import them
using 'from .views import *'.
"""

from .views_utils import *
from .views_auth import *
from .views_updater import *
from .views_pages import *
from .views_ajax import *
from .views_notifications import *
from .views_pwa import *
from .views_post_update import *
from .views_amazon import *
from .views_simulations import *
