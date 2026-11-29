import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from PIL import Image
from mye_c_automation.ai_judge.client import JudgeClient
from mye_c_automation.budget_manager import BudgetManager


def staged_reply(value, phase, *, whole_image_overlay_scan=False):
    from mye_c_automation.ai_judge.staged_vision import INITIAL
    from mye_c_automation.ai_judge.image_action_decision import mark_disposition, mark_owner

    if phase in {'initial', 'quality'}:
        if phase == 'initial':
            result={key: value[key] for key in INITIAL}
        else:
            result=dict(decision='MATCH' if all(value['checks'].values()) else 'MISMATCH',
                abstain=value.get('abstain', False), checks=value['checks'],
                residual_watermarks=staged_reply(dict(watermarks=value.get('residual_watermarks', []),
                    preserve_regions=[], reason='Fixture review'), 'planning')['watermarks'], reason='Fixture review')
        if whole_image_overlay_scan:
            result['overlay_scan']=value.get('overlay_scan',dict(status='NONE',regions=[]))
        return result
    marks = []
    for i, mark in enumerate(value['watermarks']):
        disposition = mark_disposition(mark)
        row = dict(watermark_id=mark.get('watermark_id', f'w{i}'),
                   group_id=mark.get('group_id', f'g{i}'), kind=mark['kind'],
                   action='REMOVE_TEXT' if disposition == 'REMOVABLE' else 'KEEP',
                   owner=mark_owner(mark), content_type=mark.get('content_type', 'TEXT'))
        row.update({k: mark[k] for k in ('bbox', 'polygon') if k in mark})
        marks.append(row)
    return dict(watermarks=marks, preserve_regions=value['preserve_regions'], reason=value['reason'])


def reply_for_prompt(value, text):
    if '\nOUTPUT_JSON_SCHEMA:\n' in text:
        schema = json.loads(text.split('\nOUTPUT_JSON_SCHEMA:\n', 1)[1].split('\n', 1)[0])
        required = set(schema.get('required', []))
        whole_image_overlay_scan='overlay_scan' in required
        required.discard('overlay_scan')
        if required == {'decision', 'visual_class', 'retail_box_status', 'sku_suitability', 'abstain', 'reason'}:
            return staged_reply(value, 'initial',whole_image_overlay_scan=whole_image_overlay_scan)
        if required == {'watermarks', 'preserve_regions', 'reason'}:
            return staged_reply(value, 'planning')
        if required == {'decision', 'abstain', 'checks', 'residual_watermarks', 'reason'}:
            return staged_reply(value, 'quality',whole_image_overlay_scan=whole_image_overlay_scan)
    return value

def observation(item, decision='KEEP', **changes):
    result=dict(schema_version='image-action-decision.v2',task_type='image_action_decision',
        item_id=item['id'],image_id=item['id'],image_sha256=item['sha256'],image_type=item['image_type'],
        evidence_ids=item['evidence_ids'],confidence=.95,abstain=False,decision=decision,
        visual_class='TOY_PRODUCT',retail_box_status='ABSENT',retail_box_confidence=.95,
        retail_box_bbox=None,box_relation='UNRELATED',toy_present=True,toy_confidence=.95,
        watermarks=[],product_identity=dict(same_product_as_context='YES',model_visible='UNKNOWN',structure_match='YES',color_match='YES'),
        sku_suitability=dict(is_toy_photo=True,is_retail_box_photo=False,recommended_group='WITHOUT_RETAIL_BOX'),
        subject_complete=True,clear=True,angle='FRONT',background_complexity='SMOOTH',
        preserve_regions=[],reason='visible product')
    result.update(changes)
    return result


class VisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);p=self.root/'source.png';Image.new('RGB',(96,96),'white').save(p)
        self.item=dict(id='IMG_1',task_type='image_action_decision',local=str(p),sha256=hashlib.sha256(p.read_bytes()).hexdigest(),image_type='MAIN',evidence_ids=['SOURCE'])
        self.budget=BudgetManager({'ai_requests':30,'full_resolution_images':20});self.addCleanup(self.budget.close)
        self.budget.configure_model_budget(dict(mode='RECORD_ONLY',usage_source='FAKE_TRANSPORT'),'vision-test')

    def client(self, callback, *, wire=None):
        calls=[]
        def transport(model,item,context):
            calls.append((model,copy.deepcopy(context)))
            if wire is not None: wire.append(item)
            result=callback(model,self.item)
            if isinstance(result,dict) and result.get('schema_version')=='image-action-decision.v2':
                result=staged_reply(result,item['task_type'].removeprefix('vision_'),whole_image_overlay_scan=item.get('whole_image_overlay_scan',False))
            return {'choices':[{'message':{'content':json.dumps(result)}}],'usage':{'prompt_tokens':10,'completion_tokens':10,'total_tokens':20}}
        return JudgeClient(self.budget,self.root/'cache',transport=transport,retries=0),calls

    def decide(self,client):
        from mye_c_automation.ai_judge.image_action_decision import decide
        return decide(client,self.item,{'pid':1,'descriptionJson':'EXCLUDED'})

    def test_keep_uses_only_deepseek(self):
        client,calls=self.client(lambda m,i:staged_reply(observation(i),'initial'))
        self.assertEqual(self.decide(client)['decision'],'KEEP')
        self.assertEqual([m for m,_ in calls],['deepseek-v4.1-flash'])
        self.assertNotIn('descriptionJson',calls[0][1])

    def test_delete_uses_deepseek_without_second_reviewer(self):
        client,calls=self.client(lambda m,i:staged_reply(observation(i,'DELETE' if m==client.models[0] else 'KEEP'),'initial'))
        self.assertEqual(self.decide(client)['decision'],'DELETE')
        self.assertEqual([c[0] for c in calls],list(client.models))
        self.assertNotIn('primary_result',calls[0][1])
        self.assertEqual(len(calls),1)

    def test_bad_sha_and_coordinates_rejected(self):
        from mye_c_automation.ai_judge.image_action_decision import validate
        for changes in ({'image_sha256':'0'*64},{'retail_box_status':'PRESENT','retail_box_bbox':[-.1,0,.5,.5]}, {'confidence':float('nan')}):
            with self.assertRaises(ValueError):validate(observation(self.item,**changes),self.item)

    def test_invalid_primary_second_does_not_authorize_deletion(self):
        client,calls=self.client(lambda m,i: {} if m==client.models[0] else observation(i,'DELETE'))
        self.assertEqual(self.decide(client)['decision'],'REVIEW')
        self.assertEqual(len(calls),1)

    def test_uncertain_box_attribute_does_not_override_model_keep(self):
        client,calls=self.client(lambda m,i:staged_reply(observation(i,retail_box_status='UNCERTAIN'),'initial'))
        result=self.decide(client)
        self.assertEqual(result['decision'],'KEEP');self.assertEqual(len(calls),1)
        self.assertEqual(result['observation']['retail_box_status'],'UNCERTAIN')

    def test_factory_print_not_removable(self):
        from mye_c_automation.ai_judge.image_action_decision import validate
        mark=dict(kind='PRODUCT_PRINT',bbox=[0,.8,.2,.9],confidence=.99,preserve_overlap_risk='LOW')
        with self.assertRaises(ValueError):validate(observation(self.item,'REMOVE_TEXT',watermarks=[mark]),self.item)

    def test_cache_reused_and_context_invalidates_without_description(self):
        from mye_c_automation.ai_judge.image_action_decision import decide
        client,calls=self.client(lambda m,i:staged_reply(observation(i),'initial'))
        self.decide(client);self.decide(client)
        self.assertEqual(len(calls),1)
        decide(client,self.item,{'pid':1,'identityJson':{'modelCode':'changed'}})
        self.assertEqual(len(calls),2)

    def test_transport_error_does_not_retry_same_model(self):
        from mye_c_automation.ai_judge.image_action_decision import decide
        calls=[]
        def broken(m,i,c):calls.append(m);raise OSError('offline failure')
        client=JudgeClient(self.budget,self.root/'cache',transport=broken,retries=2)
        self.assertEqual(decide(client,self.item,{})['decision'],'REVIEW')
        self.assertEqual(calls,list(client.models))

    def test_score_free_decision_and_unknown_class_preserve_keep(self):
        client,calls=self.client(lambda m,i:staged_reply(observation(i),'initial'))
        self.assertEqual(self.decide(client)['decision'],'KEEP');self.assertEqual(len(calls),1)
        self.item['purpose']='unknown-class'
        client,_=self.client(lambda m,i:staged_reply(observation(i,visual_class='UNKNOWN'),'initial'))
        result=self.decide(client)
        self.assertEqual(result['decision'],'KEEP')
        self.assertEqual(result['observation']['visual_class'],'UNKNOWN')

    def test_outgoing_schema_uses_one_decision_confidence(self):
        import jsonschema
        from mye_c_automation.ai_judge.image_action_decision import PROMPT
        schema=json.loads(PROMPT.split('OUTPUT_JSON_SCHEMA:\n',1)[1])
        canonical=observation(self.item)
        jsonschema.validate(canonical,schema)
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(dict(canonical,decision_confidence=canonical['confidence']),schema)

    def test_legacy_confidence_alias_is_only_accepted_when_identical(self):
        from mye_c_automation.ai_judge.image_action_decision import validate
        row=observation(self.item,confidence=.86,decision_confidence=.86)
        original=copy.deepcopy(row)
        self.assertEqual(validate(row,self.item)['confidence'],.86)
        self.assertEqual(row,original)
        row['decision_confidence']=.8
        with self.assertRaisesRegex(ValueError,'AMBIGUOUS_CONFIDENCE'):
            validate(row,self.item)
        self.assertEqual(row['decision_confidence'],.8)

    def test_conflicting_confidences_cannot_be_rescued_by_second_model(self):
        client,calls=self.client(lambda model,item: dict(staged_reply(observation(item),'initial'),confidence=.86,decision_confidence=.8))
        decision=self.decide(client)
        self.assertEqual(decision['decision'],'REVIEW')
        self.assertEqual(calls[0][0],client.models[0])
        self.assertEqual(len(calls),1)

    def test_model_prompt_contains_complete_authoritative_output_schema(self):
        from mye_c_automation.ai_judge.image_action_decision import PROMPT
        marker='OUTPUT_JSON_SCHEMA:\n'
        self.assertIn(marker,PROMPT)
        sent_schema=json.loads(PROMPT.split(marker,1)[1])
        authoritative=json.loads((__import__('mye_c_automation.resources',fromlist=['resource_path']).resource_path('config')/'schemas/image-action-decision.v2.schema.json').read_text(encoding='utf-8'))
        self.assertEqual(sent_schema,authoritative)
        self.assertIn('schema_version',sent_schema['required'])
        self.assertFalse(sent_schema['additionalProperties'])
        from mye_c_automation.ai_judge.image_action_decision import validate
        invalid=observation(self.item);del invalid['schema_version']
        with self.assertRaises(ValueError):validate(invalid,self.item)
        invalid=observation(self.item);invalid['ownership_visual_guess']='UNKNOWN'
        with self.assertRaises(ValueError):validate(invalid,self.item)

    def test_prompt_does_not_receive_legacy_contract(self):
        from mye_c_automation.ai_judge.staged_vision import phase_prompt
        wire=[]
        client,_=self.client(lambda m,i: staged_reply(observation(i),'initial'),wire=wire)
        self.assertEqual(self.decide(client)['decision'],'KEEP')
        prompt=wire[0]['messages'][0]['content'][0]['text']
        prefix=phase_prompt('initial')+'\n'
        self.assertTrue(prompt.startswith(prefix))
        self.assertNotIn('EXCLUDED',prompt)
        self.assertNotIn('descriptionJson',json.loads(prompt[len(prefix):])['context'])
        self.assertEqual(wire[0]['prompt_sha256'],hashlib.sha256(prompt.encode()).hexdigest())
        with self.assertRaisesRegex(ValueError,'STAGED_VISION_REQUIRED'):
            client._request(client.models[0],self.item,{})


if __name__=='__main__':unittest.main()
