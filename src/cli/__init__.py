"""CLI command handlers.

main.py is the dispatcher; each handler module here owns one command path.
Handlers import from cli.common and orders.submission, never from main or from
another handler, so there are no circular imports.
"""
