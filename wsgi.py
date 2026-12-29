"""WSGI entry point:  flask --app wsgi <command>   or   python serve.py"""
from app import create_app

app = create_app()
