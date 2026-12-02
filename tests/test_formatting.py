import unittest
from html.parser import HTMLParser
from tg_assistant.formatting import formatted_parts
from tg_assistant.bot import Bot

class Text(HTMLParser):
    def __init__(self):super().__init__();self.text='';self.stack=[]
    def handle_starttag(self,tag,attrs):self.stack.append(tag)
    def handle_endtag(self,tag):assert self.stack.pop()==tag
    def handle_data(self,data):self.text+=data

class Formatting(unittest.TestCase):
    def test_sections_sources_escaping(self):
        result=formatted_parts('## Требует решения\n\n**Оплата**\n- A < B & C\n[Источник](https://t.me/c/123/4?a=1&b=2)')[0]
        self.assertIn('<b>Требует решения</b>',result)
        self.assertIn('• A &lt; B &amp; C',result)
        self.assertIn('<a href="https://t.me/c/123/4?a=1&amp;b=2">Источник</a>',result)
    def test_long_emoji_balanced(self):
        parts=formatted_parts(('**Заголовок**\n'+'😀'*1900+'\n\n')*3)
        for part in parts:
            parser=Text();parser.feed(part)
            self.assertFalse(parser.stack)
            self.assertLessEqual(len(parser.text.encode('utf-16-le'))//2,3000)
        self.assertEqual(sum(p.count('😀') for p in parts),5700)
    def test_transport(self):
        bot=Bot({'owner_id':123,'token':'test'});seen={}
        def call(method,**payload):seen.update(payload)
        bot.call=call;bot.send('<b>Ответ</b>',formatted=True)
        self.assertEqual(seen['parse_mode'],'HTML')
        self.assertEqual(seen['chat_id'],123)
    def test_untrusted_html(self):
        self.assertEqual(formatted_parts('<script>bad</script>')[0],'&lt;script&gt;bad&lt;/script&gt;')
