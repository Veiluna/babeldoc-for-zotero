"""T5 导航回归：语言侧、命名目标、页边/跨栏链接、目录和页码标签。"""
import json
import hashlib
import re
import unittest
from unittest.mock import patch
import pymupdf as fitz
from tests.test_split_compose import SplitComposeFixture
import ztf_split_compose as compose

class SplitLinksTests(SplitComposeFixture, unittest.TestCase):
    def test_roman_section_and_numbered_table_use_verified_printed_headings(self):
        with fitz.open() as doc:
            p=doc.new_page(width=600,height=800)
            p.insert_text((51,70),"See II and III")
            p.insert_text((119,155),"II. BACKGROUND")
            p.insert_text((136,310),"TABLE III: Timing")
            doc.xref_set_key(doc.pdf_catalog(),"Dests",
                f"<</section.2 [{p.xref} 0 R /XYZ 48 658 0] /table.caption.7 [{p.xref} 0 R /XYZ 48 501 0]>>")
            with fitz.open(stream=doc.tobytes(),filetype="pdf") as src:
                origin=src[0]
                placements=[]
                for token in ("II. BACKGROUND","TABLE III: Timing"):
                    r=tuple(origin.search_for(token)[0])
                    placements.append(compose.RegionPlacement(0,0,"a","source","en",r,r,(1,0,0,1,0,0)))
                idx=compose._navigation_index(placements)
                for name,box,x in [("section.2",origin.search_for("II")[0],119),
                                   ("table.caption.7",origin.search_for("III")[0],136)]:
                    link={"kind":fitz.LINK_NAMED,"nameddest":name,"from":box}
                    target,why,_=compose._navigation_destination(src,link,idx,"en",anchor_page=origin)
                    self.assertFalse(why)
                    self.assertAlmostEqual(target["to"].x,x,delta=.5)
                link["from"]=origin.search_for("II")[0]
                self.assertEqual(compose._navigation_destination(
                    src,link,idx,"en",anchor_page=origin)[1],"target_unmapped")

    def test_side_notice_at_same_height_does_not_force_a_page_start(self):
        ix=compose._navigation_index([
            compose.RegionPlacement(0,0,"a","source","hf",(10,200,21,205),(10,200,21,205),(1,0,0,1,0,0)),
            compose.RegionPlacement(0,0,"a","source","en",(48,200,202,209),(48,200,202,209),(1,0,0,1,0,0))])
        self.assertEqual(compose._navigation_target(ix,0,(60,203),"en"), (0,fitz.Point(60,203),""))
        self.assertEqual(compose._navigation_target(ix,0,(11,203),"en")[-1],"target_header_footer")

    def test_indented_bibliography_point_does_not_snap_to_the_other_column(self):
        ix=compose._navigation_index([
            compose.RegionPlacement(1,2,"a","source","en",(48,217,299,227),(48,217,299,227),(1,0,0,1,0,0)),
            compose.RegionPlacement(1,3,"b","source","en",(318,221,541,231),(48,221,271,231),(1,0,0,1,-270,0))])
        self.assertEqual(compose._navigation_target(ix,1,(305,218),"en"),(3,fitz.Point(35,218),""))
    def test_two_chinese_placements_use_the_visible_text_on_the_correct_sheet(self):
        box=fitz.Rect(403,125,419,135)
        ghost=compose.RegionPlacement(0,0,'a','mono','zh',(40,45,532,370),
                                     (293,45,785,370),(1,0,0,1,253,0))
        actual=compose.RegionPlacement(0,1,'b','mono','zh',(351,125,430,135),
                                      (351,125,430,135),(1,0,0,1,0,0))
        visible={(0,"zh"):[fitz.Rect(300,89,545,100)],(1,"zh"):[fitz.Rect(actual.output_box)]}
        self.assertEqual(compose._anchor_pieces(box,[ghost,actual],visible),[(actual,box)])

    def test_centered_real_section_can_recover_a_left_margin_bookmark(self):
        with fitz.open() as doc:
            page=doc.new_page(width=600,height=800)
            page.insert_text((123,155),"2. Layout analysis")
            dest=f"<</section.2 [{page.xref} 0 R /XYZ 50 658 0] /section.7 [{page.xref} 0 R /XYZ 50 658 0]>>"
            doc.xref_set_key(doc.pdf_catalog(),"Dests",dest)
            with fitz.open(stream=doc.tobytes(),filetype="pdf") as src:
                bounds=(123,143,231,157)
                rows=[compose.RegionPlacement(0,0,"a","source","en",bounds,bounds,(1,0,0,1,0,0))]
                idx=compose._navigation_index(rows)
                target,why,_=compose._navigation_destination(src,dict(kind=fitz.LINK_NAMED,nameddest="section.2"),idx,"en")
                self.assertEqual(why,"")
                self.assertAlmostEqual(target["to"].x,123,delta=1)
                _,why,_=compose._navigation_destination(src,dict(kind=fitz.LINK_NAMED,nameddest="section.7"),idx,"en")
                self.assertEqual(why,"target_unmapped")

    def test_unmapped_anchor_is_auditable_without_exporting_destination_content(self):
        events=[]
        with fitz.open() as source, fitz.open() as mono, fitz.open() as output:
            page=source.new_page()
            page.insert_link({"kind":fitz.LINK_URI, "from":fitz.Rect(10,10,40,20),
                              "uri":"https://example.invalid/private"})
            source.reload_page(page)
            stats=compose._rebuild_split_links(source,mono,output,{},log=events.append)
        self.assertEqual(stats['links_unresolved'],1)
        self.assertEqual(events,[{"event":"split_navigation_unresolved","reason":"anchor_unmapped",
                                  "source_index":0,"side":"en","link_index":0}])

    def test_caption_target_uses_next_heading_in_its_column_over_previous_span(self):
        items=[
            compose.RegionPlacement(0,0,'a','mono','span',(85,215,362,228),(85,215,362,228),
                                    (1,0,0,1,0,0)),
            compose.RegionPlacement(0,1,'b','mono','zh',(318,235,515,248),(318,235,515,248),
                                    (1,0,0,1,0,0)),
        ]
        self.assertEqual(compose._navigation_target(compose._navigation_index(items),0,(318,231),'zh'),
                         (1,fitz.Point(318,231),""))

    def test_shared_figure_is_a_destination_but_not_a_duplicate_anchor(self):
        bounds=(55,105,558,241)
        obj=compose.RegionPlacement(2,4,'a','shared','object',bounds,bounds,(1,0,0,1,0,0))
        index=compose._navigation_index([obj])
        for side in ('en','zh'):
            self.assertEqual(compose._navigation_target(index,2,(55,80),side),
                             (4,fitz.Point(55,80),""))
        self.assertNotIn(('source',2),index)

    def test_reflowed_shared_equation_maps_only_source_points_to_the_new_height(self):
        old = (55, 105, 558, 141)
        moved = (55, 125, 558, 161)
        obj = compose.RegionPlacement(2, 4, 'a', 'shared', 'object', old, moved, (1, 0, 0, 1, 0, 20))
        index = compose._navigation_index([obj])
        self.assertEqual(compose._navigation_target(index, 2, (55, 110), 'en'),
                         (4, fitz.Point(55, 130), ""))
        self.assertEqual(compose._navigation_target(index, 2, (55, 130), 'zh'),
                         (4, fitz.Point(55, 130), ""))

    def test_destination_just_above_reference_preserves_original_vertical_coordinate(self):
        p=compose.RegionPlacement(1,3,'b','source','en',(230,303,365,311),(30,303,165,311),
                                  (1,0,0,1,-200,0))
        target=compose._navigation_target(compose._navigation_index([p]),1,(231,300),'en')
        self.assertEqual(target,(3,fitz.Point(31,300),""))
        fallback=compose._navigation_target(compose._navigation_index([p]),1,(231,120),'en')
        self.assertEqual(fallback[2],"target_unmapped")

    def test_small_overlaps_never_duplicate_one_link_on_the_same_output_side(self):
        def region(y,out=0):
            bounds=(50,y,150,y+10)
            return compose.RegionPlacement(0,out,'a','mono','span',bounds,bounds,(1,0,0,1,0,0))
        hits=compose._anchor_pieces(fitz.Rect(80,100,96,111),
                                    [region(91),region(100),region(100),region(110),region(100,1)])
        self.assertEqual([(p.out,tuple(box)) for p,box in hits],
                         [(0,(80,100,96,110)),(1,(80,100,96,110))])

    def test_clipped_chart_ink_cannot_duplicate_a_text_link_on_the_other_language(self):
        box = fitz.Rect(102, 163, 137, 177)
        src = (90, 163, 182, 177)
        main = compose.RegionPlacement(0, 0, 'a', 'mono', 'zh', src, (290, 163, 382, 177),
                                       (1, 0, 0, 1, 200, 0))
        spans = [compose.RegionPlacement(0, n, 'ab'[n], 'mono', 'span',
                     (114, 51, 123, 221), (114, 51, 123, 221), (1,0,0,1,0,0)) for n in (0, 1)]
        selection = {(0, 'zh'): [fitz.Rect(main.output_box)],
                     (0, 'span'): [fitz.Rect(90, 42, 165, 145)]}
        self.assertEqual(compose._anchor_pieces(box, [main, *spans], selection), [(main, box)])
        self.assertEqual(len(compose._anchor_pieces(box, spans, selection)), 2)
        selection[(0, 'span')].append(fitz.Rect(110, 160, 126, 180))
        self.assertEqual(len(compose._anchor_pieces(box, [main, *spans], selection)), 3)

    def test_explicit_top_destinations_keep_their_language_without_guessing_a_body_line(self):
        items = [compose.RegionPlacement(0, 0, 'a', 'source', 'en', (52,95,251,108),
                                         (52,95,251,108), (1,0,0,1,0,0)),
                 compose.RegionPlacement(0, 0, 'a', 'mono', 'zh', (52,95,251,108),
                                         (302,95,501,108), (1,0,0,1,250,0))]
        index = compose._navigation_index(items)
        with fitz.open() as doc:
            doc.new_page(width=600, height=800)
            ref = doc.page_xref(0)
            doc.xref_set_key(doc.pdf_catalog(), "Dests",
                             f"<</page.1 [{ref} 0 R /XYZ 45 782 0] /page.2 [{ref} 0 R /XYZ 45 782 0]>>")
            with fitz.open(stream=doc.tobytes(), filetype="pdf") as source:
                for kind, side, x, y, name, mapped in [
                        (fitz.LINK_NAMED, "en", 52, 18, "page.1", True),
                        (fitz.LINK_NAMED, "en", 52, 18, "page.2", False),
                        (fitz.LINK_GOTO, "zh", 302, 0, None, True),
                        (fitz.LINK_GOTO, "zh", 302, 18, None, False)]:
                    link = dict(kind=kind, page=0, to=fitz.Point(45,y), nameddest=name)
                    target, reason, _ = compose._navigation_destination(source, link, index, side)
                    self.assertEqual(target["to"], fitz.Point(x,0))
                    self.assertEqual(reason, "" if mapped else "target_unmapped")

    def test_real_fit_width_maps_its_top_to_the_first_sheet_on_each_side(self):
        index = compose._navigation_index([
            compose.RegionPlacement(0, sheet, 'ab'[sheet], doc, side, (x,70,x+210,550),
                                    (out,70,out+210,550), (1,0,0,1,out-x,0))
            for sheet,x in [(1,310),(0,42)]
            for doc,side,out in [('source','en',42),('mono','zh',310)]
        ])
        with fitz.open() as doc:
            doc.new_page(width=600, height=800)
            ref = doc.page_xref(0)
            doc.xref_set_key(doc.pdf_catalog(), "Dests",
                f"<</ref [{ref} 0 R /FitH 512] /empty [{ref} 0 R /FitH null]>>")
            with fitz.open(stream=doc.tobytes(),filetype="pdf") as source:
                for name,side,x in [('ref','en',42),('ref','zh',310),('empty','en',42)]:
                    link = dict(kind=fitz.LINK_NAMED,nameddest=name,page=0)
                    target, reason, _ = compose._navigation_destination(source, link, index, side)
                    if name == 'empty':
                        self.assertTrue(reason)
                        continue
                    self.assertEqual(reason, "")
                    self.assertEqual(target["page"], 0)
                    self.assertEqual(target["to"], fitz.Point(x,288))

    def test_document_modal_starts_drive_layers_regions_links_and_toc(self):
        layout=self.fixture()
        for path in (self.source,self.mono,self.root/'variants.pdf'):
            with fitz.open(path) as doc:
                # Right-column start 250 minus left start 30 is 220, not half-width 200.
                for index,page in enumerate(doc):
                    for xref in page.get_contents():
                        data=doc.xref_stream(xref)
                        if b'230 ' in data:
                            data=data.replace(b'230 ',b'250 ')
                        # 后一页段首缩进是离群值；全文仍共用前一页众数差 220。
                        if (index//3 if path==self.root/'variants.pdf' else index)==1:
                            data=data.replace(b' 30 ',b' 40 ').replace(b' 250 ',b' 270 ')
                        doc.update_stream(xref,data)
                if path!=self.root/'variants.pdf':
                    doc[0].insert_link({'kind':fitz.LINK_GOTO,'from':fitz.Rect(30,110,58,122),
                        'page':1,'to':fitz.Point(275,120)})
                    if path==self.source:
                        doc.set_toc([[1,'right',2,{'kind':fitz.LINK_GOTO,'to':fitz.Point(275,120)}]])
                doc.saveIncr()
        with fitz.open(self.source) as source:
            analysis=compose.analyze_source(source,layout)
            origins, missing = compose.column_origin_status(source,analysis,{i:{'columns':2} for i in range(2)})
            self.assertEqual(origins,(30,250))
            self.assertFalse(missing)
            self.assertEqual(origins[1]-origins[0],220)
        self.run_compose(layout)
        with fitz.open(self.output) as doc:
            for n,page in enumerate(doc):
                words={w[4]:w[0] for w in page.get_text('words')}
                self.assertEqual(words[('LEFT' if n%2==0 else 'RIGHT')+chr(65+n//2)],
                    30 if n//2==0 else 40 if n%2==0 else 50)
                self.assertEqual(words[('ZHLEFT' if n%2==0 else 'ZHRIGHT')+str(n//2)],
                    250 if n//2==0 else 260 if n%2==0 else 270)
            self.assertEqual(sorted(l['to'].x for l in doc[0].get_links()),[55,275])
            self.assertEqual(doc.get_toc(False)[0][3]['to'].x,55)
            regions=self.layout(doc)['pages'][0]['regions']
            self.assertTrue(any(r['k']=='zh' and r['r'][0]==250 for r in regions))

    def prefixes(self, doc):
        tree=doc.xref_get_key(doc.pdf_catalog(),'PageLabels/Nums')[1]
        return [doc.xref_get_key(int(ref),'P')[1]
                for ref in re.findall(r'\d+ (\d+) 0 R',tree)]

    def test_navigation_and_page_labels(self):
        layout=self.fixture()
        for path, x in ((self.source,30),(self.mono,30)):
            with fitz.open(path) as doc:
                doc[0].insert_link({'kind':fitz.LINK_GOTO,'from':fitz.Rect(x,110,x+28,122),
                                    'page':1,'to':fitz.Point(240,120)})
                doc[0].insert_link({'kind':fitz.LINK_URI,'from':fitz.Rect(x,110,x+28,122),
                                    'uri':'https://example.org/'})
                if path==self.source:
                    doc.set_toc([[1,'Right column',2,{'kind':fitz.LINK_GOTO,'to':fitz.Point(240,120)}]])
                    doc.xref_set_key(doc.pdf_catalog(),'PageLabels','<</Nums [0 <</P <feff7b2c4e00> >>]>>')
                doc.saveIncr()
        stats=self.run_compose(layout)
        self.assertEqual(stats['toc_entries'],1)
        self.assertEqual(stats['labels_unresolved'],0)
        with fitz.open(self.output) as doc:
            links=doc[0].get_links()
            internal=[l for l in links if l['kind']==fitz.LINK_GOTO]
            self.assertEqual({l['page'] for l in internal},{3})
            self.assertEqual(sorted(l['to'].x for l in internal),[40,240])
            self.assertEqual(sum(l.get('uri')=='https://example.org/' for l in links),2)
            self.assertEqual(doc.get_toc()[0][2],4)
            self.assertEqual([r['prefix'] for r in doc.get_page_labels()],['<FEFF7B2C4E000061>','<FEFF7B2C4E000062>']*2)

    def test_named_targets_margin_span_links_and_escaped_nested_labels(self):
        layout=self.fixture()
        uri='https://example.org/路径/(a)\\tail?q=1'
        with fitz.open(self.source) as doc:
            doc.xref_set_key(doc.pdf_catalog(),'Names',
                f'<</Dests <</Names [(right) [{doc.page_xref(1)} 0 R /XYZ 240 380 0]]>>>>')
            doc[0].insert_link({'kind':fitz.LINK_GOTO,'page':-1,'to':'right',
                'from':fitz.Rect(30,110,58,122)})
            doc[0].insert_link({'kind':fitz.LINK_URI,'uri':'https://example.org/',
                'from':fitz.Rect(10,15,100,27)})
            xref=next(l['xref'] for l in doc[0].get_links() if l.get('uri'))
            doc.xref_set_key(xref,'A/URI',fitz.get_pdf_str(uri))
            doc.xref_set_key(doc.pdf_catalog(),'PageLabels',
                '<</Kids [<</Nums [0 <</S /r /St 4 /P (A\\(\\)\\\\)>>]>>]>>')
            doc.set_toc([[1,'Top',1],[2,'Right',2,{'kind':fitz.LINK_GOTO,'to':fitz.Point(240,120)}]])
            doc.saveIncr()
        with fitz.open(self.mono) as doc:
            doc[0].insert_link({'kind':fitz.LINK_GOTO,'page':1,'to':fitz.Point(185,60),
                'from':fitz.Rect(180,55,200,65)})
            doc.saveIncr()
        stats=self.run_compose(layout)
        self.assertEqual(stats['links_unresolved'],0)
        with fitz.open(self.output) as doc:
            self.assertEqual(self.prefixes(doc),['A()\\iva','A()\\ivb','A()\\va','A()\\vb'])
            self.assertEqual([row[0] for row in doc.get_toc()],[1,2])
            for n in (0,1):
                self.assertIn(uri,[link.get('uri') for link in doc[n].get_links()])
                span=next(l for l in doc[n].get_links() if l['kind']==fitz.LINK_GOTO and l['to'].x==185)
                self.assertEqual(span['page'],2)
            named=next(l for l in doc[0].get_links() if l['kind']==fitz.LINK_GOTO and l['page']==3)
            self.assertEqual(named['to'],fitz.Point(40,120))

    def test_invalid_navigation_and_label_write_are_local_and_log_only_codes(self):
        layout=self.fixture()
        with fitz.open(self.source) as doc:
            doc[0].insert_link({'kind':fitz.LINK_GOTO,'page':1,'to':fitz.Point(240,120),
                'from':fitz.Rect(30,110,58,122)})
            doc.saveIncr()
        get_links=fitz.Page.get_links
        set_key=fitz.Document.xref_set_key
        def invalid_zoom(page):
            links=get_links(page)
            if page.parent.name==str(self.source):
                for link in links:link['zoom']=float('nan')
            return links
        failed=False
        def fail_label(doc,xref,key,value):
            nonlocal failed
            if key=='P' and not failed:
                failed=True
                raise ValueError('PRIVATE label')
            return set_key(doc,xref,key,value)
        with patch.object(fitz.Page,'get_links',invalid_zoom),patch.object(
            fitz.Document,'xref_set_key',fail_label),self.assertLogs(compose.__name__,level='WARNING') as logs:
            stats=self.run_compose(layout)
        self.assertEqual(stats['links_zoom_fallback'],1)
        self.assertEqual(stats['labels_unresolved'],1)
        self.assertEqual(stats['fallback_pages'],0)
        records=[json.loads(record.getMessage()) for record in logs.records]
        self.assertTrue(all(set(record)<={'event','reason','page'} for record in records))
        self.assertNotIn('PRIVATE',json.dumps(records))
        with fitz.open(self.output) as doc:
            self.assertEqual(len(doc),4)
            self.assertEqual(doc[0].get_links()[0]['zoom'],0)

    def test_rotated_safety_net_preserves_visual_content_and_link_positions(self):
        for rotation,cropped in ((90,False),(180,False),(270,False),(90,True)):
            with self.subTest(rotation=rotation,cropped=cropped):
                layout=self.fixture()
                expected=[]
                for path in (self.source,self.mono):
                    with fitz.open(path) as doc:
                        x,y=(100,400) if cropped else (30,450)
                        doc[0].insert_text((x,y),'BOTTOM',fontsize=10)
                        doc[0].insert_link({'kind':fitz.LINK_GOTO,'page':0,'to':fitz.Point(x,y),
                            'from':fitz.Rect(x,y-10,x+40,y+2)})
                        if cropped:doc[0].set_cropbox(fitz.Rect(50,50,350,450))
                        doc[0].set_rotation(rotation)
                        # Rendering is an exact before/after visual check, with no tolerance.
                        pixmap=doc[0].get_pixmap()
                        expected.append((pixmap.width,pixmap.height,hashlib.sha256(pixmap.samples).hexdigest()))
                        doc.saveIncr()
                self.run_compose(layout)
                with fitz.open(self.output) as doc:
                    for n in (0,1):
                        actual=doc[n].get_pixmap()
                        self.assertEqual((actual.width,actual.height,hashlib.sha256(actual.samples).hexdigest()),expected[n])
                        self.assertIn('BOTTOM',doc[n].get_text())
                        self.assertEqual(doc[n].get_links()[0]['page'],n)

if __name__=='__main__':unittest.main()
