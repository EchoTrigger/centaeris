import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
spec=importlib.util.spec_from_file_location('workload',Path(__file__).with_name('workload.py'))
workload=importlib.util.module_from_spec(spec);spec.loader.exec_module(workload)

class WorkloadFactsTests(unittest.TestCase):
    def records(self,count):
        rows=[]
        for i in range(count):
            rows.extend([SimpleNamespace(payload={'type':'tool_call','payload':{'toolName':'bash',
                'callId':'call-'+str(i),'normalizedInput':{'command':"printf '%%s\\n' %04d >> /mnt/data/retained-long-run-markers.txt; printf acceptance-long-%04d"%(i,i)}}}),
                SimpleNamespace(payload={'type':'tool_result','payload':{'callId':'call-'+str(i),
                    'resultState':'successWithOutput','modelContent':'acceptance-long-%04d'%i}})])
        return rows

    def test_counts_actual_unique_calls_and_matched_successful_outputs(self):
        self.assertEqual(workload.command_facts(self.records(1000),'acceptance-long-',1000),
            {'attemptedCommands':1000,'completedCommands':1000,'distinctCallIds':1000})

    def test_prompt_count_or_partial_or_duplicate_results_cannot_pass(self):
        rows=self.records(1000)
        for altered in (rows[:-1],rows+rows[-2:],rows[2:],rows[:-1]+[rows[1]]):
            with self.subTest(length=len(altered)),self.assertRaises(RuntimeError):
                workload.command_facts(altered,'acceptance-long-',1000)

    def test_wrong_output_and_non_success_reject(self):
        for replacement in ({'resultState':'successNoOutput','modelContent':''},
                            {'resultState':'successWithOutput','modelContent':'wrong'}):
            rows=self.records(1000);rows[-1].payload['payload'].update(replacement)
            with self.assertRaises(RuntimeError):workload.command_facts(rows,'acceptance-long-',1000)

class AutomaticInstructionsFactsTests(unittest.TestCase):
    def lines(self):
        import json
        return [json.dumps({'kind':'automaticInstructionsObserved','commandIndex':i,
            'instructionSha256':'actual-file-digest'}) for i in range(1000)]

    def test_all_actual_request_indices_and_file_digest_required(self):
        self.assertEqual(workload.instructions_facts(self.lines(),'actual-file-digest')['distinctCommandIndices'],1000)
        for lines,digest in ((self.lines()[:-1],'actual-file-digest'),
                             (self.lines(),'changed-file-digest')):
            with self.subTest(digest=digest),self.assertRaises(RuntimeError):
                workload.instructions_facts(lines,digest)

def ordered_observation(sequence,base,count,changes,purpose="main"):
    import hashlib,json
    changes=json.dumps(changes,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    dispatch='sha256:'+'a'*64
    previous=None if sequence==base else sequence-1
    preimage=json.dumps([None,None,None,purpose,sequence,base,previous,count,changes,dispatch],
        ensure_ascii=False,separators=(',',':')).encode()
    return {'baseSequence':base,'previousSequence':previous,'observationCount':count,'changes':changes,
        'dispatchMessageDigest':dispatch,
        'observationDigest':'sha256:'+hashlib.sha256(b'centaeris.model_observation_record.v1\0'+preimage).hexdigest()}


class AgentsObservationFactsTests(unittest.TestCase):
    def fixture(self, instruction='known file'):
        import json
        content={'kind':'message','message':{'messageId':'msg:session:turn:agents_context',
            'role':'user','content':'# AGENTS.md instructions for /mnt/data\n\n<INSTRUCTIONS>\n'+instruction+'\n\n</INSTRUCTIONS>'}}
        events=[SimpleNamespace(sequence=sequence,payload={'type':'model_request_started','payload':{
            'purpose':'main','observations':ordered_observation(sequence,1,1,[[0,content]] if sequence==1 else [])}})
            for sequence in range(1,1002)]
        return events,[(e.sequence,json.dumps(e.payload)) for e in events]

    def test_authoritative_records_and_exact_agents_content_are_required(self):
        records,rows=self.fixture()
        facts=workload.agents_observation_facts(records,rows,'known file\n')
        self.assertEqual(facts['mainRequestsWithAgentsInstructions'],1001)
        for invalid in (rows[1:], [(1,rows[0][1].replace('known file','different'))]+rows[1:],
                        self.fixture('different')[1]):
            with self.assertRaises(RuntimeError):
                workload.agents_observation_facts(records,invalid,'known file\n')
