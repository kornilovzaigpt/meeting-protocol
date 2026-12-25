"""Literal user/model data for Markdown displays, never canonical evidence.

Numeric entities are interpreted after Markdown tokenization; all ASCII
punctuation is encoded so links, raw HTML and autolinks cannot be introduced.
Use only outside code spans/fences and preserve trusted structural Markdown.
"""
import re
import string

_PUNCTUATION = str.maketrans({ch: f"&#{ord(ch)};" for ch in string.punctuation + "\t\r"})


def literal_markdown(value):
    """Keep the displayed text, without interpreting it as Markdown syntax."""
    text = str(value).translate(_PUNCTUATION)
    # Four leading spaces create a Markdown code block; preserve them as text
    # rather than changing the structure. Tabs were already encoded above.
    return re.sub(r"(?m)^ +", lambda match: "&#32;" * len(match.group()), text)
