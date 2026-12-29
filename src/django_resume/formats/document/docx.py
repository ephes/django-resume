"""Write document content as a Word file (Office Open XML).

The few parts a plain one-column document needs are written directly: real
headings, native bullet lists and hyperlinks, no tables, text boxes or images.
Programs that read resumes automatically therefore see the text in the order in
which people read it. The file depends on nothing but the content.
"""

import io
import zipfile
from xml.sax.saxutils import escape, quoteattr

from .content import inline_text

_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_MAIN = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006"
_WORD_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml"

# In the defaults and in the base style, because some programs read only one.
_FONT = (
    '<w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:eastAsia="Arial" w:cs="Arial"/>'
    '<w:sz w:val="20"/><w:szCs w:val="20"/>'
)

_CONTENT_TYPES = (
    f'{_XML}<Types xmlns="{_PACKAGE}/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    f'<Override PartName="/word/document.xml" ContentType="{_WORD_TYPE}.document.main+xml"/>'
    f'<Override PartName="/word/styles.xml" ContentType="{_WORD_TYPE}.styles+xml"/>'
    f'<Override PartName="/word/numbering.xml" ContentType="{_WORD_TYPE}.numbering+xml"/>'
    '<Override PartName="/docProps/core.xml" '
    'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
    "</Types>"
)
_PACKAGE_RELATIONS = (
    f'{_XML}<Relationships xmlns="{_PACKAGE}/relationships">'
    f'<Relationship Id="rId1" Type="{_OFFICE}/officeDocument" Target="word/document.xml"/>'
    f'<Relationship Id="rId2" Type="{_PACKAGE}/relationships/metadata/core-properties" '
    'Target="docProps/core.xml"/>'
    "</Relationships>"
)
_NUMBERING = (
    f'{_XML}<w:numbering xmlns:w="{_MAIN}">'
    '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="hybridMultilevel"/>'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/>'
    '<w:lvlText w:val="•"/><w:lvlJc w:val="left"/>'
    '<w:pPr><w:ind w:left="284" w:hanging="284"/></w:pPr></w:lvl></w:abstractNum>'
    '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
    "</w:numbering>"
)


def _style(style_id: str, name: str, paragraph: str = "", run: str = "") -> str:
    return (
        f'<w:style w:type="paragraph" w:styleId="{style_id}"><w:name w:val="{name}"/>'
        '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>'
        f"<w:pPr>{paragraph}</w:pPr><w:rPr>{run}</w:rPr></w:style>"
    )


def _heading(level: int, before: int, after: int, size: int) -> str:
    rule = (
        '<w:pBdr><w:bottom w:val="single" w:sz="4" w:space="2" w:color="808080"/></w:pBdr>'
        if level == 1
        else ""
    )
    return _style(
        f"Heading{level}",
        f"heading {level}",
        f'<w:keepNext/><w:keepLines/>{rule}<w:spacing w:before="{before}" '
        f'w:after="{after}"/><w:outlineLvl w:val="{level - 1}"/>',
        f'<w:b/><w:sz w:val="{size}"/>',
    )


def _styles(language: str) -> str:
    return (
        f'{_XML}<w:styles xmlns:w="{_MAIN}"><w:docDefaults><w:rPrDefault><w:rPr>'
        f"{_FONT}<w:lang w:val={quoteattr(language)}/>"
        "</w:rPr></w:rPrDefault><w:pPrDefault><w:pPr>"
        '<w:spacing w:after="60" w:line="264" w:lineRule="auto"/>'
        "</w:pPr></w:pPrDefault></w:docDefaults>"
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        f'<w:name w:val="Normal"/><w:qFormat/><w:rPr>{_FONT}</w:rPr></w:style>'
        + _style(
            "Title", "Title", '<w:spacing w:after="40"/>', '<w:b/><w:sz w:val="40"/>'
        )
        + _style("Subtitle", "Subtitle", "", '<w:sz w:val="24"/>')
        + _heading(1, 280, 100, 26)
        + _heading(2, 160, 20, 22)
        + _style("Details", "Details", "<w:keepNext/>", '<w:color w:val="404040"/>')
        + _style("Tags", "Tags", "", '<w:color w:val="404040"/><w:sz w:val="18"/>')
        + _style(
            "ListBullet",
            "List Bullet",
            '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'
            '<w:ind w:left="284" w:hanging="284"/>',
        )
        + "</w:styles>"
    )


class _Body:
    def __init__(self) -> None:
        self.paragraphs: list[str] = []
        self.links: dict[str, str] = {}

    def run(self, text: str, *, bold=False, italic=False, url="") -> str:
        formats = "<w:b/>" * bold + "<w:i/>" * italic
        if url:
            formats += '<w:color w:val="1F4E79"/><w:u w:val="single"/>'
        properties = f"<w:rPr>{formats}</w:rPr>" if formats else ""
        run = f'<w:r>{properties}<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'
        if not url:
            return run
        relation = self.links.setdefault(url, f"link{len(self.links) + 1}")
        return f'<w:hyperlink r:id="{relation}">{run}</w:hyperlink>'

    def add(self, style: str, *runs: str, ends_entry: bool = False) -> None:
        # The styles of an entry's title and details keep the next paragraph on
        # the same page. The last paragraph of an entry must not.
        keep = '<w:keepNext w:val="0"/>' if ends_entry else ""
        self.paragraphs.append(
            f'<w:p><w:pPr><w:pStyle w:val="{style}"/>{keep}</w:pPr>{"".join(runs)}</w:p>'
        )

    def add_blocks(self, blocks: list[dict]) -> None:
        for block in blocks:
            heading = block["kind"] == "heading"
            self.add(
                "ListBullet" if block["kind"] == "item" else "Normal",
                *(
                    self.run(
                        run["text"],
                        bold=heading or run.get("bold", False),
                        italic=run.get("italic", False),
                        url=run.get("url", ""),
                    )
                    for run in block["runs"]
                ),
            )


def _write_content(body: _Body, content: dict) -> None:
    if content["name"]:
        body.add("Title", body.run(content["name"]))
    if content["headline"]:
        body.add("Subtitle", body.run(content["headline"]))
    contact: list[str] = []
    for item in content["contact"]:
        if contact:
            contact.append(body.run(" | "))
        contact.append(body.run(item["text"], url=item["url"]))
    if contact:
        body.add("Normal", *contact)
    for section in content["sections"]:
        if section["title"]:
            body.add("Heading1", body.run(section["title"]))
        body.add_blocks(section["blocks"])
        if section["inline"]:
            body.add("Normal", body.run(inline_text(section["entries"])))
            continue
        for entry in section["entries"]:
            details = " | ".join(filter(None, (entry["subtitle"], entry["period"])))
            has_body = bool(entry["blocks"] or entry["tags"])
            if entry["title"]:
                body.add(
                    "Heading2",
                    body.run(entry["title"], url=entry["url"]),
                    ends_entry=not (details or has_body),
                )
            if details:
                body.add("Details", body.run(details), ends_entry=not has_body)
            body.add_blocks(entry["blocks"])
            if entry["tags"]:
                body.add("Tags", body.run(", ".join(entry["tags"])))


def render_docx(content: dict) -> bytes:
    """Return the content as an A4 Word document."""
    body = _Body()
    _write_content(body, content)
    document = (
        f'{_XML}<w:document xmlns:w="{_MAIN}" xmlns:r="{_OFFICE}"><w:body>'
        + "".join(body.paragraphs)
        + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" '
        'w:header="567" w:footer="567" w:gutter="0"/></w:sectPr></w:body></w:document>'
    )
    links = "".join(
        f'<Relationship Id="{relation}" Type="{_OFFICE}/hyperlink" '
        f'Target={quoteattr(url)} TargetMode="External"/>'
        for url, relation in body.links.items()
    )
    document_relations = (
        f'{_XML}<Relationships xmlns="{_PACKAGE}/relationships">'
        f'<Relationship Id="styles" Type="{_OFFICE}/styles" Target="styles.xml"/>'
        f'<Relationship Id="numbering" Type="{_OFFICE}/numbering" '
        f'Target="numbering.xml"/>{links}</Relationships>'
    )
    name = escape(content["name"])
    properties = (
        f'{_XML}<cp:coreProperties xmlns:cp="{_PACKAGE}/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{name}</dc:title><dc:creator>{name}</dc:creator>"
        f"<dc:language>{escape(content['language'])}</dc:language></cp:coreProperties>"
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, text in (
            ("[Content_Types].xml", _CONTENT_TYPES),
            ("_rels/.rels", _PACKAGE_RELATIONS),
            ("docProps/core.xml", properties),
            ("word/document.xml", document),
            ("word/_rels/document.xml.rels", document_relations),
            ("word/styles.xml", _styles(content["language"])),
            ("word/numbering.xml", _NUMBERING),
        ):
            # A fixed date keeps the bytes the same for the same content.
            info = zipfile.ZipInfo(path, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, text)
    return output.getvalue()
