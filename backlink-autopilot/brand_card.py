"""本机启动卡按段落和表格读取。仅在内存中提供字段，命令行只输出完整性统计。"""
from pathlib import Path
from zipfile import ZipFile
from xml.etree import ElementTree as ET
from collections import defaultdict
import re
NS='{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
MAIL=re.compile(r'[A-Za-z0-9.!#$%&*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
def paragraph(node):
    text=[]
    for child in node.iter():
        if child.tag==NS+'t':text.append(child.text or '')
        elif child.tag==NS+'tab' and not child.attrib:text.append('\t')
        elif child.tag in (NS+'br',NS+'cr'):text.append('\n')
    return ''.join(text).strip()
def lines_of(path):
    if Path(path).suffix.lower()=='.md':
        for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
            if not line.strip():continue
            field=re.fullmatch(r'- \*\*(.+?)\*\* (.+)',line)
            if field:
                key,value=field.groups()
                if value.startswith(chr(96)) and value.endswith(chr(96)):value=value[1:-1]
                yield key+'\t'+value
            else:yield re.sub(r'^#{1,2} ','',line)
        return

    with ZipFile(path) as z:
        names=['word/document.xml']+sorted(n for n in z.namelist() if re.fullmatch('word/(comments|footnotes|endnotes|header[0-9]+|footer[0-9]+).xml',n))
        for name in names:
            tree=ET.fromstring(z.read(name))
            containers=[tree.find(NS+'body')] if name=='word/document.xml' else [tree]
            for parent in containers:
                for n in parent:
                    if n.tag==NS+'p':yield paragraph(n)
                    elif n.tag==NS+'tbl':
                        for row in n.findall(NS+'tr'):
                            yield '\t'.join(' '.join(paragraph(p) for p in cell.iter(NS+'p')) for cell in row.findall(NS+'tc'))
                    else:
                        for p in n.iter(NS+'p'):yield paragraph(p)
class Card:
    def __init__(self,path):
        self.path=Path(path);self.lines=tuple(k for k in lines_of(self.path) if k)
        self.values=defaultdict(list)
        waiting=''
        for line in self.lines:
            if waiting:
                if MAIL.fullmatch(line.strip()):
                    self.values[waiting].append(line.strip())
                waiting=''
            if line.strip(' ：:') in ('登录身份','注册及登录','登录邮箱'):
                waiting=line.strip(' ：:')
                continue
            parts=[t.strip() for t in re.split(r'\t+|\u3000+',line) if t.strip()]
            if len(parts)<2:
                m=re.match(r'^(登录身份|登录邮箱|登录方式|注册及登录|联系人|商务邮箱|电话|联系电话|业务电话|凭据来源|注册密码规则|必填商务邮箱|官网首页|产品子页|品牌浏览器)\s*[：:]\s*(.+)',line,re.S)
                if not m:continue
                parts=list(m.groups())
            if len(parts[0])<=30:self.values[parts[0]].append(' '.join(parts[1:]))
    def field(self,*keys):
        values = [v for k in keys for v in self.values.get(k,[]) if v]
        if (not values or not any(re.search(r'\d', value) for value in values)) and set(keys) & {'联系电话','业务电话','电话'}:
            # 只从电话说明附近拾取正文里的号码，不把统计数字当电话。
            for line in self.lines:
                match=re.search(r'(?:业务电话|联系电话|电话|[Pp]hone|[Tt]el)[：:\s]*([+]?\d[\d(). -]{6,22}\d)',line)
                if match:values.append(match[1])
        return tuple(dict.fromkeys(values))
    def nearby(self,word):
        return tuple(self.lines[max(i-1,0):i+2] for i,x in enumerate(self.lines) if word.casefold() in x.casefold())
    def login(self):
        # 先读“登录身份”，不从联系、商务或公共发件字段推断 Google 登录身份。
        matches=self.field('登录身份','登录邮箱') or self.field('注册及登录','登录方式')
        return tuple(dict.fromkeys(addr for text in matches for addr in MAIL.findall(re.split('企业域名|企业邮箱|商务邮箱|发件身份|收发邮箱|表单邮箱',text)[0])))
    def __repr__(self):return '<本机品牌卡，字段不输出>'
if __name__=='__main__':
    from budget import guard
    guard()
    for f in sorted((Path(__file__).resolve().parent/'启动卡').glob('*启动卡_优化版.md')):
        card=Card(f)
        print(f.name,'段落',len(card.lines),'字段',len(card.values),'登录身份字段',bool(card.field('登录身份')),'登录邮箱数',len(card.login()),'电话字段',bool(card.field('联系电话','电话')))

# 每个执行进程仅在卡文件有变化时重新解析；内存缓存不保存到工作区。
from functools import lru_cache

@lru_cache(maxsize=12)
def _cached(path,mtime_ns,size):
    return Card(path)

def load_card(path):
    path=Path(path).resolve()
    info=path.stat()
    return _cached(str(path),info.st_mtime_ns,info.st_size)

def capabilities(card):
    methods=' '.join(card.field('登录方式','注册及登录'))
    login=card.login()
    rule=' '.join(card.field('凭据来源','注册密码规则'))
    register=bool(card.field('注册密码规则') and rule and not re.search('未提供|未指定|未单列|受控对话|禁止注册|没有提供', rule))
    return {'google':bool(login and re.search('谷歌|google',methods,re.I)),
            'email_link':bool(login), 'register':register,
            'business_email':bool(card.field('必填商务邮箱','商务邮箱')),
            'phone':bool(card.field('联系电话','电话','业务电话'))}
