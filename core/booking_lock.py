import asyncio

# Global async mutex serializing bookings, catalog archiving, and interval blocks.
booking_lock = asyncio.Lock()
