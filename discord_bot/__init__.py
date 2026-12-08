"""Musiql Discord bot: plays musiql tracks in voice channels, searched from chat.

Standalone client of the musiql HTTP API. It must not import the server's
settings.py, database or boto3 code: it only needs the API URL and a musiql
account (see config.py).
"""
