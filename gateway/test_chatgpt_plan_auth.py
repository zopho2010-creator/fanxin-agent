import os
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import httpx
import chatgpt_plan_auth as auth
import chatgpt_plan as plan


class MobileAuthTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory()
        self.path=Path(self.directory.name)/"plan.credentials"
        self.environment=patch.dict(os.environ,{"FANXIN_CHATGPT_PLAN_CREDENTIALS":str(self.path)})
        self.environment.start()
        auth._attempts.clear()

    def tearDown(self):
        auth._attempts.clear()
        self.environment.stop()
        self.directory.cleanup()

    def begin(self,user=1):
        info=auth.start_attempt(user)
        params=urllib.parse.parse_qs(urllib.parse.urlsplit(info["authorize_url"]).query)
        return info,params

    def callback(self,params,**overrides):
        values={"state":params["state"][0],"client_id":"oaiapp_issued","code":"one-use-secret"}
        values.update(overrides)
        return auth.REDIRECT_URI+"?"+urllib.parse.urlencode(values)

    def test_pkce_and_host_identity_are_stable_but_attempts_are_fresh(self):
        one,a=self.begin()
        two,b=self.begin()
        self.assertEqual(a["ext_agent_host_id"],b["ext_agent_host_id"])
        self.assertEqual(a["redirect_uri"],[auth.REDIRECT_URI])
        self.assertEqual(a["code_challenge_method"],["S256"])
        self.assertNotEqual(a["state"],b["state"])
        self.assertNotEqual(a["code_challenge"],b["code_challenge"])
        self.assertNotIn("verifier",str(one))
        self.assertIn(plan.PLAN_SCOPE,a["scope"][0])

    def test_wrong_state_owner_callback_and_duplicates_never_exchange(self):
        _,params=self.begin()
        urls=[self.callback(params,state="wrong"),self.callback(params).replace("127.0.0.1:8080","evil.example"),
              self.callback(params)+"&code=duplicate",self.callback(params,client_id="dynamic_agent_client")]
        with patch.object(auth.httpx,"post") as post:
            for url in urls:
                with self.assertRaises(ValueError):
                    auth.complete_attempt(1,url)
            with self.assertRaises(ValueError):
                auth.complete_attempt(2,self.callback(params))
        post.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_expired_or_declined_attempts_cannot_create_credentials(self):
        for expired in (False,True):
            _,params=self.begin()
            if expired:
                auth._attempts[1]["expires_at"]=1
            with patch.object(auth.httpx,"post") as post, self.assertRaises(ValueError):
                auth.complete_attempt(1,self.callback(params,error="access_denied"))
            post.assert_not_called()
            self.assertNotIn(1,auth._attempts)

    def test_success_saves_server_credentials_without_returning_tokens_and_replay_fails(self):
        _,params=self.begin()
        callback=self.callback(params)
        tokens={"access_token":"private-access","refresh_token":"private-refresh","id_token":"private-id","expires_in":3600}
        identity={"sub":"owner","email":"owner@example.test","iss":"https://auth.openai.com"}
        with patch.object(auth.httpx,"post",return_value=httpx.Response(200,json=tokens)) as post, \
             patch.object(auth,"validate_tokens",return_value=(identity,[plan.PLAN_SCOPE])) as validate, \
             patch.object(plan,"fetch_models",return_value=[{"slug":"sample","display_name":"Sample"}]):
            result=auth.complete_attempt(1,callback)
        body=post.call_args.kwargs["data"]
        self.assertEqual(body["redirect_uri"],auth.REDIRECT_URI)
        self.assertEqual(body["client_id"],"oaiapp_issued")
        self.assertEqual(validate.call_args.args[2],params["nonce"][0])
        self.assertTrue(result["ok"])
        self.assertNotIn("private-",str(result))
        self.assertEqual(plan.load_credentials()["ext_agent_host_id"],params["ext_agent_host_id"][0])
        with self.assertRaises(ValueError):
            auth.complete_attempt(1,callback)

    def test_failed_validation_keeps_existing_registration_unchanged(self):
        old={"client_id":"oaiapp_issued","subject":"owner","access_token":"old-secret","model":"sample"}
        plan.save_credentials(old)
        _,params=self.begin()
        self.assertEqual(params["client_id"],["oaiapp_issued"])
        self.assertNotIn("agent_name_hint",params)
        with patch.object(auth.httpx,"post",return_value=httpx.Response(200,json={"id_token":"bad"})), \
             patch.object(auth,"validate_tokens",side_effect=ValueError("OAuth account mismatch")), self.assertRaises(ValueError):
            auth.complete_attempt(1,self.callback(params))
        self.assertEqual(plan.load_credentials(),old)


if __name__=="__main__":
    unittest.main()
