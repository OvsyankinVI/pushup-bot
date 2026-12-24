"""Names for Telegram HTML messages. Plain command responses stay unformatted."""
from html import escape


def display(name, uid=None):
    label = escape(' '.join(str(name).split()) or 'Участник')
    if uid is None:
        return label
    return f'<a href="tg://user?id={int(uid)}">{label}</a>'
