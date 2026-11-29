import hashlib
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch

from PIL import Image
from mye_c_automation import watermark_discovery as discovery
from mye_c_automation.job_manager import atomic_json


class PublishedReviewTests(unittest.TestCase):
    def test_verified_bytes_not_url_decide_the_delta(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            parent,child=root/'parent',root/'child'
            parent.mkdir()
            child.mkdir()
            proof=child/'independent-verification-123'
            proof.mkdir()
            out=BytesIO()
            Image.new('RGB',(32,32),'red').save(out,format='PNG')
            content=out.getvalue()
            changed=hashlib.sha256(content).hexdigest()
            old='a'*64
            job=dict(pid=7,shop_id=2,account_fingerprint='acct',watermark_store='shop')
            atomic_json(parent/'final_inventory.json',{'contents':{old:{}}})
            atomic_json(child/'full_inventory.json',{'contents':{}})
            def verified(pairs):
                snapshot=proof/'independent_after.json'
                atomic_json(snapshot,dict(id=7,images={'main':[u for u,_ in pairs]}))
                atomic_json(child/'independent_verification.json',dict(ok=True,evidence_directory=str(proof),
                    independent_snapshot_sha256=hashlib.sha256(snapshot.read_bytes()).hexdigest(),
                    image_readback=[dict(ok=True,pool='main',index=i,url=url,observed_sha256=sha,expected_sha256=sha)
                                    for i,(url,sha) in enumerate(pairs)]))
            reader=Mock()
            reader.fetch_image.return_value=content
            reader.current_shop.return_value=2
            reader.account_fingerprint.return_value='acct'
            with patch.object(discovery,'enqueue',return_value={'reason':'PUBLISHED_IMAGES'}) as enqueue:
                verified([('changed-url',old)])
                result=discovery.queue_published_changes(child,job,parent,reader)
                self.assertEqual(result['status'],'UNCHANGED')
                reader.fetch_image.assert_not_called()
                enqueue.assert_not_called()
                verified([('changed-url',old),('changed-bytes',changed),('dup',changed)])
                reader.fetch_image.side_effect=OSError('read failed')
                self.assertEqual(discovery.queue_published_changes(child,job,parent,reader)['status'],'FAILED')
                enqueue.assert_not_called()
                reader.fetch_image.side_effect=None
                result=discovery.queue_published_changes(child,job,parent,reader)
                self.assertEqual((result['status'],result['changed_images']),('QUEUED',1))
                inv=enqueue.call_args.args[2]
                self.assertEqual(set(inv['contents']),{changed})
                self.assertEqual(len(inv['occurrences']),2)
                self.assertFalse((parent/'published_inventory.json').exists())
                self.assertEqual(json.loads((child/'full_inventory.json').read_bytes()),{'contents':{}})
