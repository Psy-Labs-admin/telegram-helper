"""Explicit analytics modes; approved cloud requests bypass generic inference."""
import os
import sys
from . import credentials


def approval_required():
    return os.environ.get('TG_ANALYSIS_BACKEND') == 'glm_approved'


def cloud_transcription_enabled():
    # A GLM key never grants permission to send audio for transcription.
    return (sys.platform == 'linux' and not credentials.required()
            and os.environ.get('TG_ANALYSIS_BACKEND') == 'amp')


def local_only():
    return not approval_required() and not cloud_transcription_enabled()


def ask(db_path, key, question, bot_id, progress=None, dialog=None):
    if approval_required():
        raise RuntimeError('GLM requests require a reviewed, approved packet')
    if local_only():
        from .local_model import ask as analyze
    else:
        from .amp_model import ask as analyze
    return analyze(db_path, key, question, bot_id, progress, dialog)
