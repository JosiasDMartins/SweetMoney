import json
import time
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async
from finances.websocket_security import WebSocketRateLimiter, WebSocketConnectionMonitor
from finances.security_logger import SecurityLogger


class UpdateConsumer(AsyncWebsocketConsumer):
    """
    Async WebSocket consumer for real-time family updates.

    Features:
    - Async for high concurrency support
    - Family-based channel groups for isolation
    - Authentication required
    - Automatic reconnection support
    """

    async def connect(self):
        """Handle new WebSocket connection"""
        # Check for restore lock file before doing anything
        from django.conf import settings
        from pathlib import Path

        restore_lock_file = Path(settings.BASE_DIR) / '.restore_lock'
        if restore_lock_file.exists():
            if settings.DEBUG:
                print("[WebSocket] Rejecting connection: Database restore in progress.")
            await self.close()
            return

        self.user = self.scope["user"]

        # Reject unauthenticated users
        if not self.user.is_authenticated:
            SecurityLogger.log_connection_rejected('unauthenticated')
            await self.close()
            return

        # Rate limiting check (async cache API so Redis never blocks event loop)
        allowed, retry_after = await WebSocketRateLimiter.acheck_connection_rate(self.user.id)
        if not allowed:
            if settings.DEBUG:
                print(
                    f"[WebSocket] Rate limit exceeded for user {self.user.username}. "
                    f"Retry after {retry_after}s"
                )
            SecurityLogger.log_connection_rejected('rate_limit_exceeded', self.user.id)
            await self.close(code=4029)  # Custom close code for rate limiting
            return

        # Get family ID using async wrapper
        try:
            family_id = await self.get_family_id_for_user()
        except Exception as e:
            # Database might be in the middle of restore operation
            # Close connection and let client retry later
            if settings.DEBUG:
                print(f"[WebSocket] Error getting family ID (DB might be restoring): {e}")
            await self.close()
            return

        if not family_id:
            # User has no family - reject connection
            SecurityLogger.log_connection_rejected('no_family', self.user.id)
            await self.close()
            return

        self.family_id = family_id
        self.family_group_name = f'family_{self.family_id}'

        # Add to family-specific group
        await self.channel_layer.group_add(
            self.family_group_name,
            self.channel_name
        )

        # Accept the connection
        await self.accept()

        # Register connection for monitoring (async cache API)
        await WebSocketConnectionMonitor.aregister_connection(self.user.id, self.channel_name)

        # Get client IP from scope
        client_ip = 'unknown'
        if 'client' in self.scope and self.scope['client']:
            client_ip = self.scope['client'][0] if self.scope['client'][0] else 'unknown'

        # Log successful connection
        SecurityLogger.log_connection_attempt(self.user.id, self.user.username, client_ip)

        if settings.DEBUG:
            print(f"[WebSocket] User {self.user.username} connected to family {self.family_id}")

    async def disconnect(self, close_code):
        """Handle WebSocket disconnection"""
        from django.conf import settings
        if hasattr(self, 'family_group_name'):
            await self.channel_layer.group_discard(
                self.family_group_name,
                self.channel_name
            )

            # Unregister connection from monitoring and log disconnection
            if hasattr(self, 'user') and self.user.is_authenticated:
                conn_info = await WebSocketConnectionMonitor.aget_connection_info(self.user.id, self.channel_name)
                duration = None
                if conn_info and 'connected_at' in conn_info:
                    duration = time.time() - conn_info['connected_at']

                SecurityLogger.log_disconnection(self.user.id, self.user.username, close_code, duration)
                await WebSocketConnectionMonitor.aunregister_connection(self.user.id, self.channel_name)

            if settings.DEBUG:
                print(f"[WebSocket] User {self.user.username} disconnected (code: {close_code})")

    async def receive(self, text_data):
        """
        Handle messages from WebSocket (client -> server)
        Currently used for ping/pong health checks
        """
        try:
            data = json.loads(text_data)
            message_type = data.get('type')

            if message_type == 'ping':
                if hasattr(self, 'user') and self.user.is_authenticated:
                    await WebSocketConnectionMonitor.aupdate_heartbeat(self.user.id, self.channel_name)

                # Respond to ping for connection health check
                await self.send(text_data=json.dumps({
                    'type': 'pong',
                    'timestamp': data.get('timestamp')
                }))
        except json.JSONDecodeError:
            # Ignore malformed messages
            pass

    async def send_update(self, event):
        """
        Handler called when group receives a message.
        This method is triggered by channel_layer.group_send()
        """
        message = event['message']

        # Send message to WebSocket client
        await self.send(text_data=json.dumps(message))

    # ============================================
    # Database Query Helpers (Async Wrappers)
    # ============================================

    @database_sync_to_async
    def get_family_id_for_user(self):
        """Get family ID for current user (async wrapper)"""
        from finances.models import FamilyMember

        family_member = FamilyMember.objects.select_related('family').filter(
            user=self.user
        ).first()

        if family_member:
            return family_member.family.id
        return None
