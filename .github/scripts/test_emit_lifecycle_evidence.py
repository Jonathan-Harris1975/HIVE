import runpy
import json, subprocess, sys, tempfile, unittest
from pathlib import Path
SCRIPT=Path(__file__).with_name("emit_lifecycle_evidence.py")
class EvidenceTests(unittest.TestCase):
 def test_unknowns_are_not_green_and_no_secret_values_are_emitted(self):
  with tempfile.TemporaryDirectory() as d:
   out=Path(d)/"evidence.json"
   subprocess.run([sys.executable,str(SCRIPT),"--repository","Example","--head-sha","a"*40,"--trigger-actor","bot","--output",str(out)],check=True,capture_output=True,text=True)
   row=json.loads(out.read_text())
   self.assertEqual(row["final_state"],"UNKNOWN")
   self.assertEqual(row["ci_gate"],"unknown")
   helpers = runpy.run_path(str(SCRIPT))
   self.assertEqual(helpers["result_status"]({"status": "completed", "conclusion": "skipped"}), "unknown")
   self.assertEqual(helpers["result_status"]({"status": "completed", "conclusion": "failure"}), "fail")
   self.assertEqual(helpers["result_status"]({"status": "requested"}), "running")
   self.assertEqual(helpers["combine_statuses"](["pass", "unknown"]), "unknown")
   self.assertEqual(helpers["combine_statuses"](["pass", "fail"]), "fail")
   self.assertEqual(row["repair_attempts"],0)
   self.assertNotIn("token",json.dumps(row).lower())
   schema=json.loads((SCRIPT.parent.parent/"schemas"/"lifecycle-evidence.schema.json").read_text())
   self.assertTrue(set(schema["required"]).issubset(row))
   self.assertTrue(set(row).issubset(schema["properties"]))
   self.assertEqual(row["schema_version"], 2)
   self.assertEqual(row["maintenance_events"], [])
   self.assertFalse(row["maintenance_collection"]["complete"])
 def test_neutral_provider_artifact_is_never_deployment_evidence(self):
  verify=runpy.run_path(str(SCRIPT))["has_exact_hive_deployment_attestation"]
  sha="a"*40
  valid={"name":f"hive-deployment-attestation-{sha}","expired":False,"size_in_bytes":10}
  neutral={**valid,"name":f"hive-immutable-runtime-observation-{sha}"}
  for rows in ([],[neutral],[{**valid,"expired":True}],[{**valid,"size_in_bytes":0}],[valid,valid]):
   self.assertFalse(verify({"total_count":len(rows),"artifacts":rows},sha))
  self.assertFalse(verify({"total_count":2,"artifacts":[valid]},sha))
  self.assertTrue(verify({"total_count":1,"artifacts":[valid]},sha))
 def test_invalid_sha_is_rejected(self):
  with tempfile.TemporaryDirectory() as d:
   result=subprocess.run([sys.executable,str(SCRIPT),"--repository","Example","--head-sha","bad","--output",str(Path(d)/"e.json")],capture_output=True,text=True)
   self.assertNotEqual(result.returncode,0)
if __name__=="__main__": unittest.main()
