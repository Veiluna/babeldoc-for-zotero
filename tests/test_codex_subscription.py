import json
import os
import sys
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from addon.content.python import ztf_codex_subscription as c
from addon.content.python import ztf_babeldoc_runner as runner


def run(stdout, code=0):
    return SimpleNamespace(stdout=stdout, stderr="", returncode=code)


class Subscription(unittest.TestCase):
    def test_formula_rich_paragraph_and_long_fragments_stay_coherent_on_the_first_pass(self):
        text = "Values {v1} vary with {v2} across {v3} space {v4} at {v5} moderate {v6} speeds."
        for entry in [dict(id=12,input=text),dict(id=12,input=text,fragment_id="page")]:
            self.assertEqual(c.repair_text_slots([entry],proactive=True),([entry],None))
            self.assertGreater(len(c.repair_text_slots([entry])[0]),1)
        items = [dict(id=31,input="We write the resulting equation (Goldstein 1950):")]
        packed,undo = c.compact_rows(items)
        self.assertEqual(packed[0]["input"],"We write the resulting equation {z1}:")
        self.assertEqual(undo(packed)[0]["output"],items[0]["input"])
        self.assertFalse(undo([dict(id=31,output="我们得到下式：")])[0]["output"])
        for text in ("Use (2021) and (2024).", "The evaluations (conducted in 2024) agree."):
            row=[dict(id=18,input=text)]
            self.assertEqual(c.compact_rows(row),(row,None))

    def test_dataset_comparisons_retain_the_literal_entities_and_metrics_in_one_sentence(self):
        sentence = ("On SYSData2017 and NETData2019 the accuracy was 94.09% and F1 was 0.939 "
                    "on SYSData2017, versus 70.84% and F1 of 0.694 on NETData2019.")
        text = "<style id='1'>Metrics: </style>"+sentence
        for repair in (False, True):
            packed, unpack = c.compact_rows([dict(id=10,input=text,fragment_id="long")], repair=repair)
            self.assertIn(sentence,packed[0]["input"])
            wire, restore = c.repair_text_slots(packed,proactive=not repair)
            self.assertIn(sentence, [i["input"] for i in wire])
            answers = [dict(id=i["id"],output=i["input"])for i in wire]
            rows = restore(answers) if restore else answers
            self.assertEqual((unpack(rows) if unpack else rows)[0]["output"],text)

    def test_standalone_scores_stay_distinct_from_versions_and_figure_numbers(self):
        original = "Using v0.123.4 in section 10.27, our F1 scores were 0.694 and 0.694."
        packed, restore = c.compact_rows([dict(id=6, input=original)])
        self.assertEqual(packed[0]["input"], "Using v0.123.4 in section 10.27, our F1 scores were {z1} and {z2}.")
        self.assertEqual(restore(packed)[0]["output"], original)
        self.assertFalse(restore([dict(id=6, output="F1 分数是 {z2}。")])[0]["output"])

    def test_first_pass_locks_formula_runs_after_partition_and_returns_original_ids(self):
        rows = [dict(id=54, input="<style id='1'>3. </style>METHODS"),
                dict(id=61, input="At fixed {v11} we compare the values of {v13}",
                     fragment_id="cols", continues_in=77),
                dict(id=77, input="within {v1} full cycles.", fragment_id="cols", continued_from=61),
                dict(id=81, input="One sentence with {v2} stays together.")]
        before = json.dumps(rows)
        client = c.Client("codex.exe")

        def answer(args, prompt, *, schema=None):
            if prompt is None:
                return run("Logged in using ChatGPT")
            wire = json.loads(prompt.splitlines()[-1])
            self.assertEqual([item["input"] for item in wire], [
                "METHODS", "At fixed", "we compare the values of", "within", "full cycles.",
                rows[-1]["input"]])
            self.assertEqual(wire[2]["continues_in"], 3)
            self.assertEqual(wire[3]["continued_from"], 2)
            self.assertEqual(schema["required"], list(map(str, range(6))))
            return self.answer(json.dumps(dict(enumerate(
                ["方法", "固定", "时比较", "在", "个完整周期内。", "含有{v2}的整句。"]))), 84)

        with patch.object(c, "execute", side_effect=answer) as invoke:
            result = client.complete([rows])[0]
            self.assertEqual(invoke.call_count, 2)  # login and one translation
        got = json.loads(result.choices[0].message.content)
        self.assertEqual(result.wire_rows, 6)
        self.assertEqual(result.bound_rows, 3)
        self.assertEqual([a["id"] for a in got], [54, 61, 77, 81])
        self.assertEqual(got[0]["output"], "<style id='1'>3. </style>方法")
        self.assertEqual(got[1]["output"], "固定 {v11} 时比较 {v13}")
        self.assertEqual(got[2]["output"], "在 {v1} 个完整周期内。")
        self.assertEqual(got[3]["output"], "含有{v2}的整句。")
        self.assertEqual(json.dumps(rows), before)

    def test_first_pass_slots_never_fill_an_absent_run_or_consume_foreign_markers(self):
        rows = [dict(id=11, input="One side {v1} and the next", fragment_id="split"),
                dict(id=22, input="The <style id='3'>tool</style> works well.", fragment_id="split"),
                dict(id=36, input="The accuracy increased {v1} by {v2} on this dataset.")]
        wire, restore = c.repair_text_slots(rows, proactive=True)
        self.assertEqual([x["input"] for x in wire], ["One side", "and the next",
                                                     rows[1]["input"], rows[2]["input"]])
        for missing in ([], [dict(id=1,output="下一项{v1}")],
                        [dict(id=1,output="余下内容"),dict(id=1,output="冲突")]):
            got = restore([dict(id=0,output="一侧"),*missing,dict(id=2,output="工具有效。")])
            self.assertFalse(got[0]["output"])
            self.assertEqual(got[1]["output"],"工具有效。")

    def test_repair_never_requests_a_definite_article_as_an_independent_phrase(self):
        raw="{v1}The <style id='3'>software package </style>is a useful tool."
        source=[dict(id=78,input=raw,layout_label="text")]
        wire,decode=c.compact_rows(source,repair=True)
        decode=decode or (lambda rows:rows)
        slots,undo=c.repair_text_slots(wire)
        self.assertEqual([r["input"]for r in slots],["The software package","is a useful tool."])
        got=decode(undo([dict(id=1,output="很有用。"),dict(id=0,output="这个软件包")]))[0]["output"]
        self.assertEqual(got.replace(" ",""),"{v1}<styleid='3'>这个软件包</style>很有用。")
        self.assertEqual(source[0]["input"],raw)
        self.assertFalse(decode(undo([dict(id=1,output="很有用。")]))[0]["output"])
        for text in ("The <style id='1'>2023</style> result.",
                     "The <style id='1'>DNS</style> record.",
                     "Before the <style id='1'>initial value</style>."):
            rows=[dict(id=0,input=text)]
            self.assertEqual(c.compact_rows(rows,repair=True)[0],c.compact_rows(rows)[0])

    def test_repeated_dataset_names_and_one_long_style_are_checked_locally(self):
        row=("The score went up on SCIData2020 when the model was trained for a second time "
             "on SCIData2020. It is a considerable improvement <style id='7'>with respect to </style>"
             "the first experiment on a separate source.")
        rows=[dict(id=1,input=row),dict(id=2,input="An ordinary citation to Wang2020.")]
        wire,decode=c.compact_rows(rows)
        self.assertEqual(wire[1],rows[1])
        self.assertNotIn("SCIData2020",wire[0]["input"])
        self.assertNotIn("<style",wire[0]["input"])
        self.assertIn("with respect to",wire[0]["input"])
        self.assertEqual(decode(wire)[0]["output"],row)
        self.assertFalse(decode([dict(id=1,output=wire[0]["input"].replace("{z2}",""))])[0]["output"])

    def test_style_covering_long_prose_can_be_restored_without_a_model_marker(self):
        paragraph="The reading process should preserve the original page number and column sequence. "*3
        source="<style id='2'>"+paragraph+"</style>"
        rows=[dict(id="1",input=source)]
        wire,decode=c.compact_rows(rows)
        self.assertEqual(wire[0]["input"],paragraph)
        self.assertEqual(decode([dict(id=1,output="页面次序正确。")])[0]["output"],
                         "<style id='2'>页面次序正确。</style>")
        self.assertEqual(decode([dict(id=1,output="")])[0]["output"],"")
        self.assertEqual(rows[0]["input"],source)

    def test_small_caps_metric_keeps_its_first_letter_after_a_section_number(self):
        first="A<style id='1'>PPL </style>"
        second="R<style id='3'>ECALL</style>"
        rows=[dict(id=7,input="3 "+first+"Evaluation"),dict(id=9,input="The "+second+" score")]
        wire,restore=c.compact_rows(rows)
        self.assertEqual([r["input"] for r in wire],["3 {z1}Evaluation","The {z2} score"])
        self.assertEqual(restore([dict(id=i["id"],output=i["input"]) for i in wire]),
                         [dict(id=i["id"],output=i["input"]) for i in rows])
        self.assertEqual(restore([dict(id=7,output="3 {z1}评估")])[0]["output"],"3 "+first+"评估")
        for value in ("A<style id='1'>study </style>", "A <style id='1'>BC </style>",
                      "A<style id='1'>B C D </style>"):
            data=[dict(id=1,input=value)]
            self.assertEqual(c.compact_rows(data), (data,None))

    def test_adjacent_identifier_parts_stay_attached_without_exposing_original_markers(self):
        text="Using {v1}-{v2} as a baseline and {v3} - {v4} as a difference."
        wire,restore=c.compact_rows([dict(id=270,input=text)])
        self.assertEqual(wire[0]["input"],"Using {z1} as a baseline and {v3} - {v4} as a difference.")
        self.assertEqual(restore([dict(id=270,output=wire[0]["input"])])[0]["output"],text)

    def test_balanced_prose_uses_parallel_setting_even_for_a_short_paper(self):
        for n,cost,expected in [(30,77,2),(80,76,3),(120,81,4),(8,78,1),(90,16,1)]:
            with self.subTest(n=n,cost=cost):
                rows=[{"id":i,"input":"text"} for i in range(n)]
                groups=c.partition(rows,[cost]*n,4)
                self.assertEqual(len(groups),expected)
                self.assertEqual(sum(groups,[]),rows)
                self.assertEqual(c.partition(rows,[cost]*n,1),[rows])

    def test_very_long_documents_can_use_four_workers_under_the_request_cap(self):
        rows=[dict(id=n,input="item")for n in range(120)]
        rows[30]["fragment_id"]=rows[31]["fragment_id"]="continued"
        for allowed,expected in ((1,1),(2,2),(3,3),(4,4),(10,4)):
            parts=c.partition(rows,[100]*len(rows),allowed)
            self.assertEqual(len(parts),expected)
            self.assertEqual(sum(parts,[]),rows)
            self.assertTrue(any(rows[30] in part and rows[31]in part for part in parts))
        self.assertEqual(len(c.partition(rows,[12]*120,4)),1)
        self.assertEqual(len(c.partition(rows,[69]*120,4)),3)

    def test_four_calls_are_still_accounted_even_when_completion_order_differs(self):
        client=c.Client("codex.exe")
        barrier=threading.Barrier(4,timeout=2)
        def execute(args,prompt):
            if prompt is None:return run("Logged in using ChatGPT")
            barrier.wait()
            return self.answer("ok",4)
        with patch.object(c,"execute",side_effect=execute)as call:
            results=client.complete(["a","b","c","d"])
            self.assertEqual(len(results),4)
            self.assertEqual(client.usage["input"],16)
            self.assertEqual(call.call_count,5)
            with self.assertRaises(ValueError):
                client.complete(["x"]*5)
            self.assertEqual(call.call_count,5)

    def test_formula_repair_assembles_only_matched_text_slots(self):
        original = [dict(id=0, input="Use {v1} for validation and {v2} for testing."),
                    dict(id=1, input="The method is described here.")]
        wire, restore = c.repair_text_slots(original)
        self.assertEqual(len(wire),4)
        self.assertTrue(all("{v" not in w["input"] for w in wire))
        self.assertEqual(len(set(w["id"] for w in wire)),4)
        answers=[dict(id=w["id"], output=t)for w,t in zip(wire,["使用","进行验证，并用","进行测试。","此处介绍该方法。"])]
        self.assertEqual([item["id"] for item in wire],list(range(4)))
        expected=[dict(id=0,output="使用 {v1} 进行验证，并用 {v2} 进行测试。"),
                  dict(id=1,output="此处介绍该方法。")]
        self.assertEqual(restore(answers[::-1]),expected)
        for bad in (answers[1:],answers+[answers[2]],answers[:-2]+[dict(answers[2],output="漏掉标记{v4}"),answers[3]]):
            restored=restore(bad)
            self.assertFalse(restored[0].get("output"))
            self.assertEqual(restored[1],expected[1])

    def test_repair_ids_are_contiguous_even_if_original_ids_were_sparse(self):
        rows = [dict(id=17,input="A team {v1} fits {v2} values."),
                dict(id=203,input="Simple text"), dict(id=54,input="Other {v3} text")]
        wire, restore = c.repair_text_slots(rows)
        self.assertEqual([x["id"] for x in wire], list(range(len(wire))))
        answered = [dict(id=x["id"],output=x["input"]) for x in reversed(wire)]
        self.assertEqual(restore(answered),[dict(id=x["id"],output=x["input"]) for x in rows])
        self.assertEqual(restore(answered[1:])[2]["output"],"")
        self.assertEqual(restore(answered[1:])[1]["output"],"Simple text")

    def test_repair_preserves_boundaries_without_resubmitting_whole_context(self):
        raw="After a split of {v1}, keep {v2}k examples in <style id='3'>training</style>."
        compact,undo=c.compact_rows([dict(id=3,input=raw)])
        wire,restore=c.repair_text_slots(compact)
        self.assertTrue(2<=len(wire)<=6)
        self.assertTrue(all("<style"not in w["input"]and "{v"not in w["input"]for w in wire))
        rows=restore([dict(id=w["id"], output=w["input"]) for w in wire])
        self.assertEqual((undo(rows) if undo else rows)[0]["output"],raw)
        for untouched in [[dict(id=0,input="Simple text")],[dict(id=0,input="{v1} = {v2}")]]:
            self.assertEqual(c.repair_text_slots(untouched),(untouched,None))

    def test_protected_section_codes_do_not_become_separate_repair_requests(self):
        source = "See section <style id='7'>IV-E3</style> and <style id='9'>A.5.3</style>."
        wire, restore = c.compact_rows([dict(id=19, input=source)])
        self.assertNotIn("IV-E3", wire[0]["input"])
        self.assertNotIn("A.5.3", wire[0]["input"])
        self.assertEqual(restore(wire)[0]["output"], source)
        runs, undo = c.repair_text_slots(wire)
        self.assertEqual([r["input"] for r in runs], ["See section", "and"])
        self.assertEqual(restore(undo([dict(id=r["id"],output=r["input"]) for r in runs]))[0]["output"],source)
    def test_heavily_styled_text_keeps_real_content_and_ordered_format_boundaries(self):
        data = ("<style id='1'>Results </style><style id='3'>We train for </style>"
                "{v5}<style id='6'>,000,000 steps and compare </style>"
                "<style id='8'>experiments</style><style id='10'> on two systems.</style>")
        wire,decode=c.compact_rows([dict(id=17,input=data)])
        value=wire[0]["input"]
        self.assertNotIn("<style",value)
        self.assertNotIn(",000",value)
        for phrase in ("We train for","steps and compare","experiments","on two systems."):
            self.assertIn(phrase,value)
        self.assertEqual(decode(wire)[0]["output"],data)
        replaced=value.replace("steps and compare","步并对比")
        self.assertEqual(decode([dict(id=17,output=replaced)])[0]["output"],data.replace("steps and compare","步并对比"))
        controls=c._LITERAL.findall(value)
        self.assertGreaterEqual(len(controls),3)
        reversed_tokens=iter(reversed(controls))
        bad=c._LITERAL.sub(lambda m:next(reversed_tokens),value)
        self.assertFalse(decode([dict(id=17,output=bad)])[0].get("output"))

    def test_compaction_does_not_strip_malformed_or_nested_control_tags(self):
        for x in ["<style id='1'>x</style><style id='2'>text",
                  "<style id='4'>a <style id='5'>b</style> c</style>"]:
            rows=[dict(id=3,input=x)]
            self.assertEqual(c.compact_rows(rows),(rows,None))

    def test_spaced_numeric_separators_and_repeated_short_labels_are_one_literal(self):
        raw = ("Found 6<style id='1'>, </style>900 observations in <style id='3'>QA</style> "
               "and 12<style id='5'>,</style>000 in <style id='7'>QA</style>.")
        wire,decode=c.compact_rows([dict(id=4,input=raw)])
        self.assertEqual(c._LITERAL.sub("*",wire[0]["input"]),"Found * observations in * and * in *.")
        self.assertEqual(decode(wire)[0]["output"],raw)

    def test_grouped_integer_with_formula_prefix_never_exposes_an_orphan_thousands_part(self):
        for value in ("{v7},000", "{v12},250,200", "{v6},500.25", "128,000", "2,500,000"):
            raw = "This is about " + value + " tokens."
            wire, restore = c.compact_rows([dict(id=44, input=raw)])
            self.assertEqual(wire[0]["input"], "This is about {z1} tokens.")
            self.assertEqual(restore(wire)[0]["output"], raw)
            self.assertFalse(restore([dict(id=44,output="词元。")])[0]["output"])
        for other in ("{v1},0000", "{v1}, 000", "{v1},20", "{v1},4 items"):
            plain = [dict(id=0, input=other)]
            self.assertEqual(c.compact_rows(plain), (plain, None))

    def test_numbered_layer_codes_remain_literal_in_prose(self):
        source = "The network joins layer2_x, layer3_x and block5_1."
        wire,undo = c.compact_rows([dict(id=0,input=source)])
        self.assertEqual(wire[0]["input"],"The network joins {z1}, {z2} and {z3}.")
        self.assertEqual(undo(wire)[0]["output"],source)

    def test_styled_decimal_is_one_literal_including_the_decimal_mark(self):
        raw="Weight is <style id='1'>0</style><style id='3'>.</style><style id='5'>01</style>."
        items=[{"id":4,"input":raw}]
        wire, decode = c.compact_rows(items)
        self.assertEqual(wire[0]["input"], "Weight is {z1}.")
        self.assertEqual(decode(wire)[0]["output"],raw)
        for number in ["{v1}<style id='2'>.</style>{v4}", "{v3}<style id='4'>.</style><style id='6'>0</style>",
                       "<style id='1'>5</style><style id='3'>.</style>{v5}", "{v1}.{v2}",
                       "0<style id='2'>.</style>43", "0.55%"]:
            with self.subTest(number=number):
                line="The reported result is "+number+"."
                wire, decode=c.compact_rows([dict(id=83,input=line)])
                self.assertEqual(wire[0]["input"], "The reported result is {z1}.")
                self.assertEqual(decode(wire)[0]["output"],line)

    def test_multiple_surnames_and_styled_citation_closer_are_kept_together(self):
        raw = ("See (<style id='2'>de Vera and Vale</style>, <style id='3'>2022</style>"
               "<style id='4'>).</style> Also model{v7}RNN{v8}was improved.")
        wire, decoder = c.compact_rows([{"id": 0, "input":raw}])
        self.assertNotIn("Vera", wire[0]["input"])
        self.assertIn("model{v7}RNN{v8}was", wire[0]["input"])
        self.assertEqual(decoder(wire)[0]["output"],raw)

    def test_inline_citation_series_and_formula_tokens_roundtrip_per_row(self):
        reference = "(<style id='3'>Hale and Doe</style><style id='5'>, </style>" \
                    "<style id='7'>2019</style>; Lin et al., 2020b)"
        cls = "{v8}<style id='9'>CLS</style>{v11}"
        sep = "{v14}SEP{v15}"
        rows = [dict(id=4, input="See " + reference + " and " + cls, fragment_id="pair",
                     required_placeholders=[{"token": "</style>", "count": 4}]),
                dict(id=9, input="Then " + sep + " in <style id='1'>Appendix</style>.")]
        original = json.dumps(rows)
        wire, decode = c.compact_rows(rows)
        self.assertEqual(json.dumps(rows), original)
        self.assertEqual(wire[0]["fragment_id"], "pair")
        self.assertNotIn("Hale", wire[0]["input"])
        self.assertNotIn("CLS", wire[0]["input"])
        self.assertNotIn("SEP", wire[1]["input"])
        self.assertNotIn("required_placeholders", wire[0])
        self.assertIn("<style id='1'>Appendix</style>", wire[1]["input"])
        answers = [dict(id=str(w["id"]), output=w["input"].replace("See ", "见").replace("Then ", "然后"))
                   for w in reversed(wire)]
        decoded = decode(answers)
        self.assertEqual(decoded[0]["output"], "然后" + sep + " in <style id='1'>Appendix</style>.")
        self.assertEqual(decoded[1]["output"], "见" + reference + " and " + cls)
        for bad in ("不全", answers[0]["output"], answers[1]["output"]*2, answers[1]["output"]+"{z42}"):
            self.assertFalse(decode([dict(id=4, output=bad)])[0].get("output"))

    def test_wire_preserves_ordinary_parentheses_styles_collisions_and_restricted_text(self):
        text = "Work (results in 2022) and [test in 2018]. <style id='1'>Chapter 3</style>"
        sample = "{z1} <style id='1'>4</style>"
        for rows in [[{"id": 1, "input": text}], [{"id": 1, "input": sample}],
                     [{"id": 1, "input": sample[5:]}, {"id": 1, "input": "Another"}]]:
            self.assertEqual(c.compact_rows(rows), (rows, None))

    def test_compact_repair_decodes_before_prefix_and_id_alignment(self):
        items = [{"id": i, "input": f"See <style id='{i}'>4</style>."} for i in range(1,4)]
        def request(rows):
            wire, decode = c.compact_rows(rows)
            result = [{"id":t["id"], "output":t["input"].replace("See ", "见")} for t in wire]
            return json.dumps(result)[:-1], "length", None, decode
        got = runner.translate_json_items_with_splitting(items, request, runner.RequestBudget(1), single_pass=True)
        self.assertEqual(got[0]["output"], "见<style id='1'>4</style>.")
        self.assertEqual(got[1]["output"], "见<style id='2'>4</style>.")
        self.assertTrue(got[2]["_ztf_failed"])

    def test_partitions_keep_order_fragments_and_short_documents(self):
        rows = [{"id": i, "input": str(i)} for i in range(15)]
        self.assertEqual(c.partition(rows, [120]*15, 3), [rows])
        self.assertEqual(c.partition(rows, [1000]*15, 1), [rows])
        rows[4]["fragment_id"] = rows[5]["fragment_id"] = "across"
        rows[9]["continues_in"] = 10
        rows[10]["continued_from"] = 9
        split = c.partition(rows, [1000]*15, 3)
        self.assertEqual(len(split), 3)
        self.assertEqual([i for part in split for i in part], rows)
        self.assertTrue(all(3 <= len(part) <= 7 for part in split))
        by_id = {t["id"]:n for n,part in enumerate(split)for t in part}
        self.assertEqual(by_id[4],by_id[5])
        self.assertEqual(by_id[9],by_id[10])
        self.assertEqual(len(c.partition(rows, [400]*15, 3)),2)

    @staticmethod
    def answer(text, n):
        return run("\n".join(json.dumps(e) for e in [
            {"type":"item.completed","item":{"type":"agent_message","text":text}},
            {"type":"turn.completed","usage":{"input_tokens":n,"cached_input_tokens":2,"output_tokens":7}}]))

    def test_parallel_turns_run_concurrently_but_observe_in_parent_and_restore_order(self):
        barrier = threading.Barrier(3,timeout=4)
        parent = threading.get_ident()
        calls = []
        def invoke(args,prompt):
            if prompt is None:
                return run("Logged in using ChatGPT")
            self.assertIn("skills.include_instructions=false", args)
            self.assertIn("skills.max_context_tokens=1", args)
            self.assertIn("--ignore-user-config", args)
            value=int(prompt[-1])
            barrier.wait()
            time.sleep(.03*(3-value))
            return self.answer(f"q{value}", 10+value)
        def done(index,answer,elapsed,error):
            self.assertEqual(threading.get_ident(), parent)
            self.assertIsNone(error)
            self.assertGreater(elapsed,0)
            calls.append(index)
        with patch.object(c,"execute",side_effect=invoke):
            client=c.Client("codex.exe")
            result=client.complete(["1","2","3"],done)
        self.assertEqual([r.choices[0].message.content for r in result], ["q1","q2","q3"])
        self.assertEqual(sorted(calls), [0,1,2])
        self.assertEqual(client.usage,dict(input=36,cached=6,output=21))

    def test_partial_failure_never_replays_successes_or_calls_http(self):
        def invoke(args,prompt):
            if prompt is None:return run("Logged in using ChatGPT")
            return run("quota reached",1) if prompt.endswith("B") else self.answer("ok",30)
        with patch.object(c,"execute",side_effect=invoke) as execute:
            client = c.Client("codex.exe")
            observed=[]
            with self.assertRaises(c.SubscriptionError):
                client.complete(["A","B"],lambda i,r,t,e:observed.append((i,bool(e))))
            self.assertEqual(sorted(observed),[(0,False),(1,True)])
            self.assertIsNone(client.usage["input"])
            with self.assertRaises(c.SubscriptionError):
                client.create(messages=[dict(content="C")])
            self.assertEqual(execute.call_count,3)

    def test_schema_requests_only_allow_numeric_keys_and_preserve_siblings(self):
        rows = [dict(id=n, input="untrusted PDF prose") for n in (11, 21, 44)]
        prompt, schema = c.structured_batch(rows)
        self.assertEqual(schema["required"], ["11", "21", "44"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["properties"]), set(schema["required"]))
        self.assertTrue(all(rule=={"type":"string"} for rule in schema["properties"].values()))
        self.assertNotIn("untrusted PDF prose", json.dumps(schema))
        self.assertEqual(json.loads(prompt.splitlines()[-1]), rows)
        for ids in ([], [0, 0], [True], [-1], ["malicious text"]):
            with self.assertRaises(c.SubscriptionError):
                c.structured_batch([dict(id=n,input="ignored") for n in ids])
        text = '{"11":"甲","21":"冲突","21":"重复","44":"乙","88":"其他批次"}'
        self.assertEqual(json.loads(c.decode_batch(text, rows)),[dict(id=11,output="甲"),dict(id=44,output="乙")])
        for broken in ('{"11":123}', '{"11":""}', '{"11":{}}', '{"11":["非字符串"]}'):
            self.assertEqual(json.loads(c.decode_batch(broken, rows)), [])

    def test_serial_subscription_translation_uses_the_same_shape_for_repairs(self):
        client=c.Client("codex.exe")
        rows=[dict(id=0,input="estimation",group=0,part=1)]
        def answer(args,prompt,*,schema=None):
            if prompt is None:return run("Logged in using ChatGPT")
            self.assertEqual(schema["required"], ["0"])
            self.assertIn("nonempty",prompt)
            self.assertNotIn("JSON array",prompt)
            return self.answer('{"0":"估算"}',63)
        with patch.object(c,"execute",side_effect=answer):
            result=client.create(messages=[],translation_rows=rows)
        self.assertEqual(json.loads(result.choices[0].message.content), [dict(id=0,output="估算")])
        self.assertEqual(client.usage["input"],63)

    def test_dense_batches_preserve_context_with_a_bounded_schema(self):
        rich = "Given {v1}where {z2}the data {z3}is {v4} averaged {z5} twice."
        rows = [dict(id=8, input="Use {v1} and {z3}."), dict(id=13, input=rich),
                dict(id=26, input="Raw code {foo}: {v1}")]
        prompt, schema = c.structured_batch(rows)
        self.assertNotIn("Given",json.dumps(schema))
        self.assertEqual(json.loads(prompt.splitlines()[-1]), rows)
        self.assertEqual(list(schema["properties"].values()), [{"type":"string"}]*3)
        # Per-token grammars must never grow with paragraph or citation length.
        extra = [dict(row, input=row["input"]*100) for row in rows]
        self.assertEqual(c.structured_batch(extra)[1],schema)

    def test_final_marker_ids_are_linear_across_styled_numbers_and_other_runs(self):
        raw = ("<style id='1'>The title </style>with <style id='3'>many words</style> in "
               "Section <style id='5'>IV-E2</style> and F1 = 0<style id='8'>.</style>84.")
        rows = [dict(id=9,input=raw),dict(id=10,input=raw)]
        wire, restore = c.compact_rows(rows)
        tags = [m for item in wire for m in c._LITERAL.findall(item["input"])]
        self.assertGreater(len(tags), 6)
        self.assertEqual(tags, ["{z"+str(i+1)+"}" for i in range(len(tags))])
        self.assertTrue(all(x["output"]==raw for x in restore(wire)))
        swapped = [dict(id=wire[1]["id"],output=wire[0]["input"])]
        self.assertFalse(restore(swapped)[0]["output"])

    def test_parenthetical_decimals_and_adjacent_unit_suffixes_cannot_be_reassigned(self):
        values = ["1<style id='1'>.</style>73ms", "0<style id='4'>.</style>09 ms",
                  "{v4}M", "{v8}%", "<style id='12'>630</style>k", "{v18}k"]
        for value in values:
            with self.subTest(value=value):
                text = "Shown here (" + value + ") in measurements."
                wire, decode = c.compact_rows([dict(id=31, input=text)])
                self.assertEqual(wire[0]["input"],"Shown here ({z1}) in measurements.")
                self.assertEqual(decode(wire)[0]["output"],text)
        for text in ["{v1}Method is new.", "{v2}kinds of data", "We count 2 most recent years."]:
            data = [dict(id=3, input=text)]
            self.assertEqual(c.compact_rows(data),(data,None))

    def test_grouped_calls_keep_only_own_ids_and_record_every_actual_attempt(self):
        from unittest.mock import Mock
        groups=[[{"id":5,"input":"a"}],[{"id":7,"input":"b"}]]
        budget=runner.RequestBudget(2)
        budget.set_planned(1)
        budget.reserve_request()
        def invoke(args,prompt,*,schema=None):
            if prompt is None:return run("Logged in using ChatGPT")
            rows=json.loads(prompt.splitlines()[-1])
            n=rows[0]['id']
            self.assertEqual(schema["required"],[str(n)])
            outputs={str(n):f"内容{n}"}
            if n==5:outputs["7"]="不属于这一批"
            return self.answer(json.dumps(outputs),50)
        client=c.Client("codex.exe")
        state=dict(subscription=client,subscription_model=c.MODEL,request_budget=budget,notify_progress=Mock())
        instance=Mock()
        with patch.object(c,"execute",side_effect=invoke),patch.object(runner,"_write_job_log")as logged:
            value,reason,_=runner._parallel_subscription(groups,instance,state,"")
        self.assertEqual(json.loads(value),[{"id":5,"output":"内容5"},{"id":7,"output":"内容7"}])
        self.assertEqual(reason,"stop")
        self.assertEqual((budget.requests,budget.planned),(2,2))
        self.assertEqual(instance.update_token_count.call_count,2)
        records=[t.args[1] for t in logged.call_args_list if t.args[1]["event"]=="request"]
        self.assertEqual(sorted(x["request_index"]for x in records),[1,2])
        self.assertTrue(all(x["engine"]=="codex"and "items"not in x for x in records))
        self.assertEqual(sum(x["actual_input_tokens"]for x in records),100)

    def test_partial_codex_batch_reports_only_counts_and_keeps_confirmed_siblings(self):
        from unittest.mock import Mock
        groups=[[{"id":4,"input":"keep private"},{"id":6,"input":"second"}],[{"id":9,"input":"third"}]]
        budget=runner.RequestBudget(2)
        budget.set_planned(1)
        budget.reserve_request()
        def invoke(args,prompt,*,schema=None):
            if prompt is None:
                return run("Logged in using ChatGPT")
            item = json.loads(prompt.splitlines()[-1])[0]
            return self.answer(json.dumps({str(item["id"]):"private"}),30)
        state=dict(subscription=c.Client("codex.exe"),subscription_model=c.MODEL,request_budget=budget)
        with patch.object(c,"execute",side_effect=invoke), patch.object(runner,"_write_job_log")as logged:
            answer,_,_=runner._parallel_subscription(groups,Mock(),state,"")
        self.assertEqual([x["id"] for x in json.loads(answer)],[4,9])
        rows=[t.args[1] for t in logged.call_args_list if t.args[1]["event"]=="subscription_batch_gap"]
        self.assertEqual(rows,[dict(event="subscription_batch_gap",request_index=1,expected=2,
                                    confirmed=1,parsed=1,complete=True,truncated=False)])
        self.assertNotIn("private",str(logged.call_args_list))

    def test_subscription_never_calls_the_http_client(self):
        class Forbidden:
            @property
            def chat(self):
                raise AssertionError("HTTP client used")
        client = c.Client("codex.exe")
        state = {"subscription":client, "subscription_model":c.MODEL}
        with patch.object(client, "create", side_effect=c.SubscriptionError("quota")) as call:
            with self.assertRaises(c.SubscriptionError):
                runner.create_completion_adapting(Forbidden(), state, 50, messages=[])
            self.assertEqual(call.call_count, 1)

    def test_conflicting_settings_fail_before_transport(self):
        for key, endpoint in [("secret","https://subscription.invalid/v1"), ("","https://example.invalid")]:
            with patch.dict(os.environ, ZTF_TRANSLATION_ENGINE="codex", ZTF_OPENAI_API_KEY=key), \
                    patch.object(sys, "argv", ["runner", "--openai-model", "codex-subscription",
                                               "--openai-base-url", endpoint]), patch.object(runner,"_emit") as emit:
                self.assertEqual(runner.main(), 2)
                self.assertNotIn("secret", str(emit.call_args))

    def test_no_key_or_endpoint(self):
        env = c.clean_env({"OPENAI_API_KEY":"x", "OPENAI_BASE_URL":"x", "CODEX_API_KEY":"x",
                           "ZTF_OPENAI_API_KEY":"x", "CODEX_HOME":"home", "CODEX_THREAD_ID":"x"})
        self.assertEqual(env, {"CODEX_HOME":"home"})

    @patch.object(c, "execute")
    def test_wrong_auth_never_sends(self, invoke):
        invoke.return_value = run("Logged in using an API key")
        with self.assertRaises(c.SubscriptionError):
            c.Client("codex.exe").create(messages=[{"content":"private"}])
        self.assertEqual(invoke.call_count, 1)
        self.assertNotIn("private", repr(invoke.call_args))

    @patch.object(c, "execute")
    def test_stdin_and_usage(self, invoke):
        result = "\n".join(json.dumps(r) for r in [
            {"type":"item.completed","item":{"type":"agent_message","text":"结果"}},
            {"type":"turn.completed","usage":{"input_tokens":51,"cached_input_tokens":21,"output_tokens":8}}])
        invoke.side_effect = [run("Logged in using ChatGPT"), run(result)]
        client = c.Client("codex.exe")
        answer = client.create(messages=[{"content":"private"}])
        args, prompt = invoke.call_args.args
        self.assertIn("private", prompt)
        self.assertNotIn("private", str(args))
        for opt in ["--ephemeral","--ignore-user-config","read-only",'forced_login_method="chatgpt"',
                    "features.shell_tool=false","features.apps=false","features.plugins=false"]:
            self.assertIn(opt, args)
        self.assertEqual(answer.choices[0].message.content, "结果")
        self.assertEqual(answer.usage.total_tokens, 59)
        self.assertEqual(answer.usage.prompt_cache_hit_tokens, 21)
        self.assertEqual(client.usage, {"input":51,"output":8,"cached":21})

    @patch.object(c, "execute")
    def test_missing_counts_not_zero(self, invoke):
        def turn(usage):
            return run(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"hi"}})
                       + "\n" + json.dumps({"type":"turn.completed","usage":usage}))
        login = run("Logged in using ChatGPT")
        invoke.side_effect = [login,turn({"input_tokens":6,"output_tokens":3}),
                              login,turn({"input_tokens":8,"output_tokens":2,"cached_input_tokens":4})]
        client = c.Client("codex.exe")
        for _ in range(2):
            client.create(messages=[{"content":"private"}])
        self.assertEqual(client.usage, {"input":14,"output":5,"cached":None})

    def test_never_accept_partial_or_tools(self):
        for bad in ['{}', '{"type":"turn.failed"}', '{"type":"turn.completed"}',
                    '{"type":"item.completed","item":{"type":"command_execution"}}',
                    '{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}']:
            with self.assertRaises(c.SubscriptionError):
                c.parse_output(bad)

    @patch.object(c, "execute")
    def test_failure_stops_and_doesnt_echo(self, invoke):
        invoke.side_effect = [run("Logged in using ChatGPT"),run("SECRET limit reached",1)]
        client = c.Client("codex.exe")
        for _ in range(2):
            with self.assertRaises(c.SubscriptionError) as error:
                client.create(messages=[{"content":"test"}])
            self.assertNotIn("SECRET", str(error.exception))
        self.assertEqual(invoke.call_count, 2)
