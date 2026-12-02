"""Small, escaped Markdown subset rendered as balanced Telegram HTML."""
import html
import re

TOKEN = re.compile(r'(`[^`\n]+`|\*\*[^*\n]+\*\*|\[[^\]\n]+\]\(https?://[^\s)]+\))')

def inline(text):
    result=[]
    for part in TOKEN.split(text):
        if part.startswith('`') and part.endswith('`') and len(part)>2:
            result.append('<code>'+html.escape(part[1:-1])+'</code>')
        elif part.startswith('**') and part.endswith('**') and len(part)>4:
            result.append('<b>'+html.escape(part[2:-2])+'</b>')
        elif re.fullmatch(r'\[[^\]\n]+\]\(https?://[^\s)]+\)',part):
            label,url=part[1:-1].split('](',1)
            result.append('<a href="'+html.escape(url,quote=True)+'">'+html.escape(label)+'</a>')
        else:result.append(html.escape(part))
    return ''.join(result)

def render(text):
    lines=[]
    for line in text.split('\n'):
        heading=re.match(r'^#{1,6}\s+(.+)$',line)
        if heading:line='<b>'+html.escape(heading.group(1).strip('*'))+'</b>'
        else:line=inline(re.sub(r'^\s*[-*]\s+','• ',line))
        lines.append(line)
    return '\n'.join(lines)

def formatted_parts(text):
    # Split source at paragraph/line/word boundaries, before inserting HTML tags.
    # <= 3000 UTF-16 units even when the answer consists entirely of emoji.
    pending=text.strip();parts=[]
    while pending:
        size=0;end=0
        for c in pending:
            width=2 if ord(c)>0xffff else 1
            if size+width>3000:break
            size+=width;end+=1
        if end<len(pending):
            for separator in ('\n\n','\n',' '):
                cut=pending.rfind(separator,0,end)
                if cut>end//2:end=cut;break
        part=pending[:end];pending=pending[end:].lstrip()
        if part.strip():parts.append(render(part))
    return parts or ['—']
