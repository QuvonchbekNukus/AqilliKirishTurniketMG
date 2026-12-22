import csv,io,os,zipfile,xml.etree.ElementTree as ET
from pathlib import Path

def safe(v):
    v=str(v if v is not None else '')
    if v.lstrip().startswith(('=','+','-','@','\t','\r')):v="'"+v
    return v

def csv_bytes(headers,rows):
    f=io.StringIO();w=csv.writer(f);w.writerow([safe(v) for v in headers]);w.writerows([safe(v) for v in row] for row in rows);return f.getvalue().encode('utf-8-sig')

def xlsx_bytes(headers,rows):
    # Inline strings are not spreadsheet formulas; no external resources/macros.
    ns='http://schemas.openxmlformats.org/spreadsheetml/2006/main';ET.register_namespace('',ns)
    ws=ET.Element('{'+ns+'}worksheet');data=ET.SubElement(ws,'{'+ns+'}sheetData')
    for i,row in enumerate([headers]+list(rows),1):
        r=ET.SubElement(data,'{'+ns+'}row',r=str(i))
        for j,val in enumerate(row):
            c=ET.SubElement(r,'{'+ns+'}c',r=chr(65+j)+str(i),t='inlineStr');s=ET.SubElement(c,'{'+ns+'}is');t=ET.SubElement(s,'{'+ns+'}t');t.text=''.join(ch for ch in str(val or '') if ord(ch)>=32 or ch in '\t\n\r');t.set('{http://www.w3.org/XML/1998/namespace}space','preserve')
    f=io.BytesIO()
    with zipfile.ZipFile(f,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml','''<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>''')
        z.writestr('_rels/.rels','''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>''')
        z.writestr('xl/workbook.xml','''<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Events" sheetId="1" r:id="rId1"/></sheets></workbook>''')
        z.writestr('xl/_rels/workbook.xml.rels','''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>''')
        z.writestr('xl/worksheets/sheet1.xml',ET.tostring(ws,encoding='utf-8',xml_declaration=True))
    return f.getvalue()

def pdf_bytes(title,headers,rows):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape,A4
    from reportlab.platypus import SimpleDocTemplate,Table,TableStyle,Paragraph,Spacer
    from reportlab.lib.styles import ParagraphStyle
    from xml.sax.saxutils import escape
    font='DejaVuSans'
    candidates=[
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        str(Path(os.environ.get('WINDIR',r'C:\Windows'))/'Fonts'/ 'segoeui.ttf'),
        str(Path(os.environ.get('WINDIR',r'C:\Windows'))/'Fonts'/ 'arial.ttf'),
    ]
    font_path=next((path for path in candidates if os.path.isfile(path)),None)
    if font_path is None:
        raise RuntimeError('Unicode TTF font is required to generate PDF reports')
    pdfmetrics.registerFont(TTFont(font,font_path))
    s=ParagraphStyle('main',fontName=font,fontSize=8,leading=11,wordWrap='CJK'); head=ParagraphStyle('title',fontName=font,fontSize=15,leading=19)
    f=io.BytesIO();doc=SimpleDocTemplate(f,pagesize=landscape(A4),leftMargin=30,rightMargin=30,topMargin=30,bottomMargin=30)
    vals=[[Paragraph(escape(str(v or '')),s) for v in row] for row in [headers]+list(rows)]
    tbl=Table(vals,repeatRows=1,colWidths=[(landscape(A4)[0]-60)/len(headers)]*len(headers));tbl.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP'),('BACKGROUND',(0,0),(-1,0),colors.HexColor('#d6e4ea')),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor('#f1f5f7')]),('GRID',(0,0),(-1,-1),.25,colors.HexColor('#a6b4bb'))]))
    doc.build([Paragraph(escape(title),head),Spacer(1,14),tbl]);return f.getvalue()
