import copy
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import native_merge_receipt as n

class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.slug="Jonathan-Harris1975/HIVE"
        self.head,self.base,self.merge,self.producer_sha=("a"*40,"b"*40,"c"*40,"d"*40)
        self.bot={"login":"renovate[bot]","type":"Bot"}
        self.actions={"login":"github-actions[bot]","type":"Bot"}
        self.pr={"number":4,"user":self.bot,"base":{"ref":"main","sha":self.base},
                 "head":{"sha":self.head,"repo":{"full_name":self.slug}},
                 "merged":True,"merged_by":self.actions,"merge_commit_sha":self.merge}
        self.run={"id":6,"run_attempt":1,"head_sha":self.head,"head_repository":{"full_name":self.slug},
                  "event":"pull_request","status":"completed","conclusion":"success","actor":self.bot,
                  "triggering_actor":self.bot,"path":".github/workflows/ci.yml",
                  "pull_requests":[{"number":4,"head":{"sha":self.head}}]}
        self.context={"GITHUB_EVENT_NAME":"workflow_run","GITHUB_REF":"refs/heads/main",
                      "GITHUB_SHA":self.producer_sha,"GITHUB_RUN_ATTEMPT":"1","GITHUB_RUN_ID":"5",
                      "GITHUB_WORKFLOW_REF":self.slug+"/"+n.WORKFLOW+"@refs/heads/main",
                      "GITHUB_REPOSITORY":self.slug}
        self.trigger={"action":"completed","workflow_run":self.run}
        self.result={"merged":True,"sha":self.merge}
        self.receipt=n.build_receipt(self.pr,self.result,"SQUASH",self.slug,self.context,self.trigger,self.producer_sha)
        self.event={"classification":{"eligibility":"eligible","admission_state":"success",
                    "reason":"verified_routine_dependency_or_action_update","base_sha":self.base,"head_sha":self.head},
                    "repository_slug":self.slug,"head_sha":self.head,"base_sha":self.base,
                    "merge":{"sha":self.merge,"verified":True},"attribution":{"mode":"unknown"},
                    "interventions":[],"origins":[],"checks":{"verified":True,"head_sha":self.head},
                    "deployment":{"runtime_verified":True,"revision":self.merge}}
        name=n.receipt_name(4,self.head)
        self.rows={
          "/actions/artifacts?name="+name+"&per_page=100":{"total_count":1,"artifacts":[{
              "id":7,"name":name,"expired":False,"digest":"sha256:"+"e"*64,
              "workflow_run":{"id":5,"head_sha":self.producer_sha,"head_branch":"main"}}]},
          "/actions/runs/5/attempts/1":{"id":5,"run_attempt":1,"head_sha":self.producer_sha,
              "head_repository":{"full_name":self.slug},"head_branch":"main","event":"workflow_run",
              "path":n.WORKFLOW,"status":"completed","conclusion":"success"},
          "/actions/runs/6/attempts/1":self.run,
          "/actions/runs/5/attempts/1/jobs?per_page=100":{"total_count":1,"jobs":[{
              "name":"native_merge","conclusion":"success","run_id":5,"run_attempt":1,
              "steps":[{"name":"Retain direct routine merge receipt","conclusion":"success"}]}]},
          "/pulls/4/reviews?per_page=100&page=1":[],
          "/pulls/4/commits?per_page=100&page=1":[{"sha":self.head,"author":self.bot,
              "committer":{"login":"web-flow","type":"User"},"commit":{"verification":{"verified":True}}}],
          "/issues/4/timeline?per_page=100&page=1":[{"event":"committed","sha":self.head},
              {"event":"merged","id":12,"actor":self.actions,"commit_id":self.merge}],
        }
    def test_terminal_exact_workflow_to_receipt_to_attribution(self):
        self.assertEqual(self.receipt["merge_sha"],self.merge)
        result=n.verify_receipt(self.pr,self.event,self.rows.__getitem__,[],lambda *_:self.receipt)
        self.assertEqual((result["mode"],result["verified"],result["origin"]),
                         ("autonomous",True,"unattended_automation"))
    def test_build_holds_attempt_manual_source_and_missing_terminal(self):
        for context,trigger,result in [
            ({**self.context,"GITHUB_RUN_ATTEMPT":"2"},self.trigger,self.result),
            ({**self.context,"GITHUB_EVENT_NAME":"workflow_dispatch"},self.trigger,self.result),
            (self.context,{**self.trigger,"workflow_run":{**self.run,"triggering_actor":{"login":"owner"}}},self.result),
            (self.context,self.trigger,{"merged":True}),
            (self.context,self.trigger,{"merged":False,"sha":self.merge}),
        ]:
            self.assertIsNone(n.build_receipt(self.pr,result,"SQUASH",self.slug,context,trigger,self.producer_sha))
    def test_consumer_unknown_on_missing_forged_or_intervened(self):
        cases=[("producer_run_id",12),("merge_sha","f"*40),("source_run_id",5),("producer_run_attempt",2)]
        for field,value in cases:
            bad={**self.receipt,field:value}
            self.assertIsNone(n.verify_receipt(self.pr,self.event,self.rows.__getitem__,[],lambda *_:bad))
        self.assertIsNone(n.verify_receipt(self.pr,self.event,self.rows.__getitem__,
                          [{"user":{"login":"owner","type":"User"}}],lambda *_:self.receipt))
        event=copy.deepcopy(self.event);event["deployment"]["runtime_verified"]=False
        self.assertIsNone(n.verify_receipt(self.pr,event,self.rows.__getitem__,[],lambda *_:self.receipt))
        rows=copy.deepcopy(self.rows);rows["/issues/4/timeline?per_page=100&page=1"].append(
            {"id":88,"event":"labeled","actor":{"login":"owner","type":"User"}})
        self.assertIsNone(n.verify_receipt(self.pr,self.event,rows.__getitem__,[],lambda *_:self.receipt))
        rows=copy.deepcopy(self.rows);rows["/actions/runs/5/attempts/1/jobs?per_page=100"]["jobs"][0]["steps"][0]["conclusion"]="skipped"
        self.assertIsNone(n.verify_receipt(self.pr,self.event,rows.__getitem__,[],lambda *_:self.receipt))
    def test_artifact_digest_and_single_member(self):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w") as z: z.writestr(n.FILENAME,json.dumps(self.receipt))
        raw=buf.getvalue();digest="sha256:"+hashlib.sha256(raw).hexdigest()
        with patch("native_merge_receipt.urllib.request.build_opener") as opener:
            opener.return_value.open.return_value=io.BytesIO(raw)
            self.assertEqual(n.download_artifact(self.slug,7,digest,"test-only"),self.receipt)
            opener.return_value.open.return_value=io.BytesIO(raw)
            with self.assertRaises(ValueError):n.download_artifact(self.slug,7,"sha256:"+"a"*64,"test-only")
    def test_best_effort_write_failure_no_exception(self):
        with patch.dict(os.environ,{"GITHUB_EVENT_NAME":"workflow_run","GITHUB_EVENT_PATH":"/definitely-not-existent"}):
            n.retain_direct_receipt(self.pr,self.result,"SQUASH",self.slug)

if __name__=="__main__":unittest.main()
