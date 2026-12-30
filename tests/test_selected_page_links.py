"""选页翻译的保留页必须通过文字与位置核验，再使用原链接位置。"""
import sys
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon/content/python"))
import ztf_links as links


class SelectedPageLinks(unittest.TestCase):
    def test_first_author_survives_even_when_only_vote_is_wrapped_coauthor(self):
        with fitz.open() as doc:
            doc.new_page()
            doc.new_page()
            page = doc[0]
            page.insert_text((32, 90), "See Mason and\nReed, 2020)", fontsize=10)
            for token in ("Mason and", "Reed", "2020"):
                page.insert_link({"kind": fitz.LINK_GOTO, "from": page.search_for(token)[0] + (0, 4, 0, -3),
                                  "page": 1, "to": fitz.Point(34, 180)})
            doc.reload_page(page)
            rows = links._source_links(doc, [])
            self.assertEqual(len(rows), 3)
            self.assertEqual({r.get("_reference_identity") for r in rows}, {("Mason", "2020")})

    def test_publisher_named_anchor_needs_the_actual_source_and_translated_caption(self):
        with fitz.open() as origin, fitz.open() as translated:
            a, b = origin.new_page(), translated.new_page()
            a.insert_text((34, 267), "Fig. 12. A comparison.", fontsize=10)
            b.insert_text((38, 264), "图12. 对比", fontname="china-s", fontsize=10)
            b.insert_text((38, 98), "图12列出了结果", fontname="china-s", fontsize=10)
            target = {"page": 0, "type": "goto", "point": [34, 262], "nameddest": "fig8089"}
            point = links._publisher_caption(a, b, target, "12")
            self.assertTrue(point and 244 <= point[1] <= 264)
            self.assertIsNone(links._publisher_caption(a, b, target, "13"))
            self.assertIsNone(links._publisher_caption(a, b, dict(target, nameddest="tab8089"), "12"))
            self.assertIsNone(links._publisher_caption(a, b, dict(target, point=[34, 408]), "12"))
            blank = translated.new_page()
            self.assertIsNone(links._publisher_caption(a, blank, target, "12"))

    def test_ignore_only_zero_area_continuations_of_an_existing_source_link(self):
        def link(box, uri="https://example.org", page=0):
            return dict(source_page=page, source_from_unrotated=box,
                        destination=dict(type="uri", uri=uri))
        one = link([2, 3, 84, 11])
        zero = link([2, 3, 2, 11])
        thin = link([4, 6, 4.5, 11])
        isolated = link([2, 3, 2, 11], "https://example.com")
        other = link([2, 3, 2, 11], page=2)
        self.assertEqual(links._nonempty_link_records([zero, one, thin, isolated, other]),
                         [one, thin, isolated, other])

    def test_repeated_reference_counts_single_and_group_mentions_in_one_order(self):
        rows = [{"source_paragraph": {"id": 1},
                 "anchor": {"type": "number", "text": token},
                 "source_line": line, "source_from_unrotated": [x, y, x+5, y+10]}
                for token, line, x, y in (("4", "[4, 7]", 20, 20), ("7", "[4, 7]", 32, 20),
                                           ("7", "[7]", 40, 43), ("7", "[7]", 65, 56))]
        order = links._assign_group_ordinals(rows)
        self.assertEqual([order[i] for i in (1, 2, 3)], [(0, 3), (1, 3), (2, 3)])
        self.assertEqual(rows[1]["_cluster"]["index"], 1)

    def test_two_identical_citation_groups_require_ordinal_disambiguation(self):
        with fitz.open() as doc:
            p = doc.new_page()
            p.insert_text((20, 30), "[4, 7] and [4, 7]")
            self.assertIsNone(links._find_cluster_rect(p, p.rect, {"numbers": [4, 7], "index": 1}))
            second, _ = links._find_anchor_rect(p, {"type": "number", "text": "7"},
                                                 p.rect, None, 1, 2)
            self.assertEqual(second, p.search_for("7")[1])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "in.pdf"
        self.out = self.root / "out.pdf"
        self.make(self.source, source=True)

    def make(self, path, *, source=False, move=False):
        with fitz.open() as pdf:
            pdf.new_page(width=220, height=250)
            pdf.new_page(width=220, height=250)
            p = pdf[0]
            p.insert_text((10, 45), "Repeat", fontsize=12)
            p.insert_text((10, 110 if not move else 135), "Repeat", fontsize=12)
            pdf[1].insert_text((10, 50), "source" if source else "new text")
            if source:
                p.insert_link(dict(kind=fitz.LINK_URI, uri="https://example.org/two",
                                   **{"from": p.search_for("Repeat")[1]}))
                p.insert_link(dict(kind=fitz.LINK_GOTO, page=0, to=fitz.Point(10, 100),
                                   **{"from": p.search_for("Repeat")[0]}))
            pdf.save(path)

    def test_verified_original_page_survives_repeated_anchors_and_reruns(self):
        self.make(self.out)
        for _ in range(2):
            stats = links.restore_links(str(self.source), str(self.out),
                                        {"page_ranges": [(2, -1)]})
            self.assertEqual(stats["restored"], 2)
            self.assertEqual([r["mapped_by"] for r in stats["records"]], ["geometry"] * 2)
            with fitz.open(self.out) as result:
                hits = result[0].get_links()
                self.assertEqual(len(hits), 2)
                self.assertGreater(hits[0]["from"].y0, 90)
                self.assertEqual(hits[1]["to"], fitz.Point(10, 100))

    def test_no_preservation_from_missing_paragraphs_or_moved_words(self):
        self.make(self.out)
        for mapping in ({}, {"page_ranges": [(1, 1)]}):
            stats = links.restore_links(str(self.source), str(self.out), mapping)
            self.assertEqual(stats["restored"], 0)
        self.make(self.out, move=True)
        stats = links.restore_links(str(self.source), str(self.out), {"page_ranges": [(2, 2)]})
        self.assertEqual(stats["restored"], 0)

    def test_url_is_limited_to_the_actual_href_in_dense_footnotes(self):
        url = "https://example.org/doc"
        anchor = links._anchor_from_uri("other line " + url + " next line", url)
        self.assertEqual(anchor["text"], url)
        # 普通超链接标题仍按可见文字定位。
        self.assertEqual(links._anchor_from_uri("Project Site", url)["text"], "Project Site")

    def test_wrapped_uri_keeps_two_clickable_lines_and_leaves_isbn_alone(self):
        url = "https://doi.org/10.1145/123456"
        source = self.root / "uri.pdf"
        with fitz.open() as doc:
            p = doc.new_page()
            p.insert_text((20, 45), url, color=(0, 0, 1))
            p.insert_link({"kind": fitz.LINK_URI, "uri": url, "from": p.search_for(url)[0]})
            doc.save(source)
        with fitz.open() as doc:
            p = doc.new_page()
            p.insert_text((20, 45), "ISBN 678")
            p.insert_text((90, 45), "https://doi.org/", color=(0, 0, 1))
            p.insert_text((20, 60), "10.1145/123456", color=(0, 0, 1))
            doc.save(self.out)
        for _ in range(2):
            stats = links.restore_links(str(source), str(self.out), {})
            self.assertEqual(stats["restored"], 1)
            with fitz.open(self.out) as out:
                p = out[0]
                hits = p.get_links()
                self.assertEqual([x["uri"] for x in hits], [url, url])
                isbn = p.search_for("ISBN")[0]
                # Helvetica 的升降部框比实际字形各多出一点，上下行约重合 0.11 pt。
                core = isbn + (0, 1, 0, -1)
                self.assertFalse(any(x["from"].intersects(core) for x in hits))

    def test_detached_diacritic_can_find_one_latin_name_only(self):
        with fitz.open() as pdf:
            page = pdf.new_page()
            page.insert_font(fontname="CJK", fontbuffer=fitz.Font("cjk").buffer)
            page.insert_text((50, 60), "Borůvka", fontname="CJK")
            anchor = {"type": "text", "text": "Borˇuvka"}
            self.assertEqual(len(links._anchor_match_candidates(page, anchor, page.rect)), 1)
            page.insert_text((50, 90), "Boruvka", fontname="CJK")
            self.assertEqual(links._anchor_match_candidates(page, anchor, page.rect), [])

    def test_black_link_reflows_across_a_different_word_in_a_caption(self):
        prefix, middle, tail = "https://example.org/", "list.php?type=2&", "id=12"
        address = prefix + middle + tail
        with fitz.open() as doc:
            p = doc.new_page()
            for text, x, y in (("(" + prefix, 135, 60), (middle + tail + ")", 32, 75)):
                p.insert_text((x, y), text)
                p.insert_link({"kind": fitz.LINK_URI, "uri": address, "from": p.search_for(text)[0]})
            doc.save(self.source)
        with fitz.open() as doc:
            p = doc.new_page()
            p.insert_text((32, 80), "Caption (")
            p.insert_text((85, 80), prefix + middle)
            p.insert_text((32, 95), tail + ") Results")
            doc.save(self.out)
        for _ in range(2):
            stats = links.restore_links(str(self.source), str(self.out), {})
            self.assertEqual(stats["restored"], 2)
            with fitz.open(self.out) as doc:
                page = doc[0]
                boxes = [r["from"] for r in page.get_links() if r.get("uri") == address]
                for text in ("Caption", "Results", prefix, middle, tail):
                    r = page.search_for(text)[0]
                    self.assertEqual(sum((r.tl + r.br)/2 in box for box in boxes),
                                     int(text in address), text)

    def test_colored_superscript_is_not_a_larger_reference_or_part_of_a_word(self):
        with fitz.open() as doc:
            doc.new_page()
            doc.new_page()
            src, out = doc[0], doc[1]
            src.insert_text((50, 50), "8", fontsize=7, color=(0.5, 0, 0.5))
            out.insert_text((50, 50), "8", fontsize=9, color=(0.5, 0, 0.5))
            out.insert_text((150, 60), "8", fontsize=7, color=(0.5, 0, 0.5))
            src_box = src.search_for("8")[0]
            style = links._source_style(src, src_box)
            self.assertEqual(links._styled_hotspot(out, style, out.rect), out.search_for("8")[1])
            out.insert_text((150, 90), "8", fontsize=7, color=(0.5, 0, 0.5))
            self.assertIsNone(links._styled_hotspot(out, style, out.rect))

    def test_caption_target_requires_matching_number_in_translated_caption(self):
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((110, 245), "Figure 3: Hotspots")
            target = dict(page=0, point=[55, 75], type="goto", nameddest="figure.caption.7")
            paragraphs = [dict(source_text="Figure 3: Source", source_page=0, output_page=0,
                               source_box=[110, 230, 285, 250], output_box=[110, 230, 285, 250])]
            self.assertEqual(links._caption_point(page, target, "3", paragraphs), [55, 75])
            self.assertIsNone(links._caption_point(page, target, "4", paragraphs))
            paragraphs[0]["source_text"] = "Figure 4: Source"
            self.assertIsNone(links._caption_point(page, target, "4", paragraphs))

    def test_wrapped_translated_link_uses_only_verified_boundary(self):
        with fitz.open() as doc:
            page = doc.new_page()
            color = (0, 0, 1)
            x = 50
            for text, name in (("License", "helv"), ("4.0", "tiro"), ("Terms", "helv")):
                page.insert_text((x, 50), text, fontname=name, fontsize=8, color=color)
                x += fitz.get_text_length(text, fontname=name, fontsize=8)
            style = ("Attribution", 255, 8)
            labels = ["Attribution", "4.0 License"]
            a = links._translated_label(page, page.rect, style, (labels, 0))
            b = links._translated_label(page, page.rect, style, (labels, 1))
            self.assertAlmostEqual(a.x1, b.x0, places=2)
            self.assertAlmostEqual(b.x1, x, places=2)
            labels[1] = "Other text"
            self.assertIsNone(links._translated_label(page, page.rect, style, (labels, 1)))


if __name__ == "__main__":
    unittest.main()
