import copy,json,tempfile,unittest,urllib.error
from pathlib import Path
from unittest.mock import Mock,patch
from mye_c_automation.job_manager import JobManager
from mye_c_automation.budget_manager import BudgetManager
from mye_c_automation.ai_judge import JudgeClient
from mye_c_automation.automation_policy import AutomationPolicy
from test_auto_decision import CONFIG
from mye_c_automation import title_generation as titles

TITLE='Hot Sale Transformation NewAge NA-H74 NAH74 Megatank Action Figures Collection Gifts'
def reply(title=TITLE,warnings=None,finish='stop'):
    return dict(choices=[dict(finish_reason=finish,message=dict(content=json.dumps(dict(titleEn=title,modelCode='NA-H74',warnings=warnings or [])),reasoning_content='raw thinking retained'))])

class TitleGenerationTests(unittest.TestCase):
    def setUp(self):
        config = self.enterContext(tempfile.TemporaryDirectory())
        self.config_dir = Path(config)
        self.enterContext(patch.dict('os.environ', {'MYEC_CONFIG_DIR': config}))

    def test_only_current_shop_rules_extend_the_shared_prompt(self):
        shared = titles.make_messages(self.product(), 7)
        rules = self.config_dir / 'title-prompts'
        rules.mkdir()
        (rules / '7.md').write_text('Shop 7 prefers the official character name.', encoding='utf-8')
        (rules / '4.md').write_text('Shop 4 prefers a series label first.', encoding='utf-8')

        model = Mock(return_value=reply())
        with tempfile.TemporaryDirectory() as tmp:
            directory, job, policy, budget, judge = self.setup_job(tmp, model)
            try:
                row = titles.prepare_title(directory, job, policy, judge)[0]
                messages = model.call_args.args[1]['messages']
                self.assertTrue(messages[0]['content'].startswith(shared[0]['content'].rstrip()))
                self.assertIn('Shop 7 prefers the official character name.', messages[0]['content'])
                self.assertNotIn('Shop 4 prefers a series label first.', messages[0]['content'])
                self.assertEqual(messages[1], shared[1])
                self.assertEqual(titles.verify_title(directory, row, self.product())['titleEn'], TITLE)
                self.assertEqual((directory / 'title_generation.prompt.md').read_text(encoding='utf-8'),
                                 messages[0]['content'])
                model.assert_called_once()
                (rules / '7.md').write_text('Changed rule', encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'TITLE_PROMPT_CHANGED'):
                    titles.verify_title(directory, row, self.product())
            finally:
                budget.close()

    def product(self):return dict(id=1,title='NewAge NA-H74 威震天 变形玩具',titleEn='old',identityJson={'modelCode':'NA-H74'},descriptionJson='PRIVATE BODY',price=123,skus=[dict(skuName='NA-H74 no retail box',price=456,skuImageUrl='PRIVATE URL')])
    def setup_job(self,root,transport,enabled=True,retries=2):
        manager=JobManager(Path(root)/'jobs');job=manager.create(1,7,{'ai_requests':20},mode='auto_apply',image_workflow='v2',model_budget={'mode':'RECORD_ONLY','usage_source':'FAKE_TRANSPORT'})
        job=manager.bind_input(job['job_id'],self.product());directory=manager.directory(job['job_id'])
        (directory/'audit_product.json').write_text(json.dumps(self.product()),encoding='utf-8')
        policy=AutomationPolicy(dict(CONFIG,allow_actions={**CONFIG['allow_actions'],'TITLE_REWRITE':enabled},title_rewrite={'retries':retries,'retry_delay':0}))
        budget=BudgetManager(job['budget'],directory/'budget.sqlite');budget.configure_model_budget(job['model_budget'],job['job_id'])
        judge=JudgeClient(budget,directory/'judge_cache',transport=transport,retries=0)
        return directory,job,policy,budget,judge

    def test_incomplete_product_identity_is_deferred(self):
        for candidate in (
            'Hot Sale Action Figures Collection Gifts',
            'Hot Sale Transformation NewAge Megatank Upgrade Kit Action Figures Collection Gifts',
            TITLE,
            'Hot Sale Transformation NewAge NA-H74 Upgrade Kit Action Figures Collection Gifts',
        ):
            with self.subTest(candidate=candidate), tempfile.TemporaryDirectory() as root:
                transport = Mock(return_value=reply(candidate))
                directory, job, policy, budget, judge = self.setup_job(root, transport, retries=0)
                product = self.product() | {'title': 'NewAge NA-H74 威震天 配件包'}
                (directory / 'audit_product.json').write_text(json.dumps(product), encoding='utf-8')
                try:
                    self.assertEqual(titles.prepare_title(directory, job, policy, judge)[0]['action'], 'WEB_DEFER')
                finally:
                    budget.close()

    def test_small_scale_is_rejected_without_source_evidence(self):
        source = self.product() | {'title': 'NewAge NA-H74 威震天 迷你版'}
        required = titles.required_title_terms(source)
        self.assertEqual(titles.parse_result(reply(), 7, required=required)['titleEn'], TITLE)
        with self.assertRaisesRegex(ValueError, 'TITLE_UNSUPPORTED_SMALL_SCALE'):
            titles.parse_result(reply(TITLE.replace('Megatank', 'Megatank Small Scale')), 7, required=required)

    def test_small_scale_is_required_and_title_limit_is_128(self):
        source = self.product() | {'title': 'NewAge NA-H74 威震天 极小迷你版'}
        required = titles.required_title_terms(source)
        base = TITLE.replace('Megatank ', 'Megatank Small Scale ')
        suffix = titles.SUFFIX
        maximum = base[:-len(suffix)] + 'X' * (127 - len(base)) + ' ' + suffix

        self.assertIn('Small Scale', required)
        self.assertEqual(len(maximum), 128)
        self.assertEqual(titles.parse_result(reply(maximum), 7, required=required)['titleEn'], maximum)
        with self.assertRaisesRegex(ValueError, 'TITLE_TOO_LONG'):
            titles.parse_result(reply(maximum.replace('Megatank', 'MegatankX')), 7, required=required)
        with self.assertRaisesRegex(ValueError, 'TITLE_REQUIRED_CONTENT_MISSING'):
            titles.parse_result(reply(TITLE), 7, required=required)

    def test_compact_title_model_matches_hyphenated_source(self):
        candidate = TITLE.replace('NA-H74 NAH74', 'NAH74')
        with tempfile.TemporaryDirectory() as root:
            directory, job, policy, budget, judge = self.setup_job(root, Mock(return_value=reply(candidate)), retries=0)
            try:
                row = titles.prepare_title(directory, job, policy, judge)[0]
                self.assertEqual(row['action'], 'TITLE_REWRITE')
                self.assertEqual(titles.verify_title(directory, row, self.product())['titleEn'], candidate)
            finally:
                budget.close()

    def test_canonical_hyphenated_model_satisfies_compact_source_model(self):
        source = self.product() | {'title': '魔方 MS01 擎天柱 变形玩具', 'identityJson': {}}
        expected = 'Hot Sale Transformation MS-TOYS MS-01 OP Commander Action Figures Collection Gifts'
        for candidate, outcome in ((expected, 'TITLE_REWRITE'), (expected.replace('MS-01', 'MS-01B'), 'WEB_DEFER')):
            with self.subTest(candidate=candidate), tempfile.TemporaryDirectory() as root:
                transport = Mock(return_value=reply(candidate))
                directory, job, policy, budget, judge = self.setup_job(root, transport, retries=0)
                (directory / 'audit_product.json').write_text(json.dumps(source), encoding='utf-8')
                try:
                    self.assertEqual(titles.prepare_title(directory, job, policy, judge)[0]['action'], outcome)
                finally:
                    budget.close()

    def test_title_retry_explains_length_and_required_content(self):
        suffix = ' ' + titles.SUFFIX
        base = 'Hot Sale Transformation NewAge NA-H74 NAH74 Megatank '
        too_long = base + 'X' * (129 - len(base) - len(suffix)) + suffix
        with tempfile.TemporaryDirectory() as root:
            transport = Mock(side_effect=[reply(too_long), reply()])
            directory, job, policy, budget, judge = self.setup_job(root, transport)
            try:
                row = titles.prepare_title(directory, job, policy, judge)[0]
                self.assertEqual(titles.verify_title(directory, row, self.product())['titleEn'], TITLE)
                first, second = [entry.args[1]['messages'] for entry in transport.call_args_list]
                self.assertEqual(second[:2], first)
                feedback = second[-1]['content']
                for term in ('129', '128', 'NA-H74', 'Megatank'):
                    self.assertIn(term, feedback)
            finally:
                budget.close()

    def test_model_returns_full_title_with_configured_shop_affixes(self):
        rules = self.config_dir / 'title-prompts'
        rules.mkdir()
        (rules / '7.json').write_text(json.dumps({'prefix': 'Shop Special', 'suffix': 'Collector Gifts'}), encoding='utf-8')
        (rules / '7.md').write_text('Use the confirmed model number.', encoding='utf-8')
        complete = 'Shop Special Transformation NewAge NAH74 NA-H74 Megatank Collector Gifts'
        model = Mock(return_value=reply(complete))
        with tempfile.TemporaryDirectory() as tmp:
            directory, job, policy, budget, judge = self.setup_job(tmp, model)
            try:
                row = titles.prepare_title(directory, job, policy, judge)[0]
                self.assertEqual(row['titleEn'], complete)
                self.assertEqual(titles.verify_title(directory, row, self.product())['titleEn'], complete)
                messages = model.call_args.args[1]['messages']
                data = json.loads(messages[1]['content'])
                self.assertEqual((data['shop_prefix'], data['shop_suffix']), ('Shop Special', 'Collector Gifts'))
                self.assertIn('Use the confirmed model number.', messages[0]['content'])
                self.assertEqual(json.loads(titles.make_messages(self.product(), 4)[1]['content'])['shop_prefix'], 'In Stock')
                model.assert_called_once()
                with self.assertRaises(ValueError):
                    titles.parse_result(reply(complete.removeprefix('Shop Special ')), 7)
                with self.assertRaises(ValueError):
                    titles.parse_result(reply(complete.removesuffix(' Collector Gifts')), 7)
            finally:
                budget.close()

    def test_reference_payload_is_text_only_and_excludes_body_prices_images(self):
        p=self.product();before=copy.deepcopy(p);messages=titles.make_messages(p,7)
        data=json.loads(messages[1]['content']);self.assertEqual(data['max_title_chars'],titles.MAX_TITLE_LENGTH)
        self.assertEqual(set(data),{'title','titleEn','identityJson','skus','shop_prefix','shop_suffix','max_title_chars'})
        self.assertEqual(data['skus'],[{'skuName':'NA-H74 no retail box'}]);self.assertEqual(p,before)
        self.assertNotIn('PRIVATE',json.dumps(messages));self.assertIn('Megatank',messages[0]['content']);self.assertIn('Upgrade Kit',messages[0]['content'])
    def test_reference_format_and_shop_contract(self):
        self.assertEqual(titles.parse_result(reply(),7)['titleEn'],TITLE)
        for raw,shop in [(reply(),4),(reply('Hot Sale Hasbro '+titles.SUFFIX),7),(reply('Hot Sale Megatron '+titles.SUFFIX),7),(reply(finish='length'),7),(reply('x'*121),7)]:
            with self.subTest(shop=shop),self.assertRaises((ValueError,KeyError,TypeError)):titles.parse_result(raw,shop)

    def test_confirmed_facts_are_separate_model_input_without_product_mutation(self):
        p=self.product();before=copy.deepcopy(p);facts=['H36 and H40 are sold together as a two-figure set.']
        data=json.loads(titles.make_messages(p,7,confirmed_facts=facts)[1]['content'])
        self.assertEqual(data['confirmed_facts'],facts);self.assertEqual(p,before)

    def test_confirmed_facts_are_frozen_and_verified_in_generation(self):
        with tempfile.TemporaryDirectory() as root:
            transport=Mock(return_value=reply());d,j,p,b,judge=self.setup_job(root,transport)
            p=AutomationPolicy(dict(p.config,title_rewrite={'retries':0,'retry_delay':0,'confirmed_facts':['Two figures together']}))
            try:
                row=titles.prepare_title(d,j,p,judge=judge)[0]
                self.assertEqual(json.loads(transport.call_args.args[1]['messages'][1]['content'])['confirmed_facts'],['Two figures together'])
                f=d/'title_generation.json';r=json.loads(f.read_text());r['confirmed_facts']=['Different product'];f.write_text(json.dumps(r))
                with self.assertRaisesRegex(ValueError,'TITLE_INPUT_BINDING'):titles.verify_title(d,row,self.product())
            finally:b.close()
    def test_first_success_is_cached_without_second_review_and_uses_same_ledger(self):
        with tempfile.TemporaryDirectory() as root:
            transport=Mock(return_value=reply());d,j,p,b,judge=self.setup_job(root,transport)
            try:
                rows=titles.prepare_title(d,j,p,judge=judge);again=titles.prepare_title(d,j,p,judge=judge)
                self.assertEqual(rows,again);self.assertEqual(rows[0]['action'],'TITLE_REWRITE');self.assertEqual(rows[0]['titleEn'],TITLE)
                transport.assert_called_once();self.assertEqual(transport.call_args.args[0],'deepseek-v4.1-flash')
                record=json.loads((d/'title_generation.json').read_text());self.assertIsNone(record['calls'][0]['usage']);self.assertEqual(record['calls'][0]['raw_response']['choices'][0]['message']['reasoning_content'],'raw thinking retained')
                self.assertEqual(b._db.execute('SELECT count(*) FROM model_calls').fetchone()[0],1)
                self.assertEqual(b.snapshot()['used'].get('full_resolution_images',0),0)
                titles.verify_title(d,rows[0],self.product())
            finally:b.close()
    def test_title_attempts_are_limited_to_one_retry_even_on_resume(self):
        for configured in (None, 0, 1, 5):
            with self.subTest(configured=configured), tempfile.TemporaryDirectory() as root:
                transport = Mock(side_effect=[TimeoutError(), reply(finish='length'), reply(), reply()])
                directory, job, policy, budget, judge = self.setup_job(root, transport)
                options = {'retry_delay': 0}
                if configured is not None:
                    options['retries'] = configured
                policy = AutomationPolicy(dict(policy.config, title_rewrite=options))
                expected_attempts = 1 if configured == 0 else 2
                try:
                    row = titles.prepare_title(directory, job, policy, judge)[0]
                    self.assertEqual(row['action'], 'WEB_DEFER')
                    self.assertEqual(transport.call_count, expected_attempts)
                    record_path = directory / 'title_generation.json'
                    before = record_path.read_bytes()
                    self.assertEqual(titles.prepare_title(directory, job, policy, judge)[0], row)
                    self.assertEqual(transport.call_count, expected_attempts)
                    self.assertEqual(record_path.read_bytes(), before)
                    self.assertEqual(len(json.loads(before)['calls']), expected_attempts)
                finally:
                    budget.close()

    def test_interrupted_title_request_consumes_its_attempt(self):
        with tempfile.TemporaryDirectory() as root:
            transport = Mock(side_effect=[KeyboardInterrupt(), TimeoutError(), reply()])
            directory, job, policy, budget, judge = self.setup_job(root, transport)
            try:
                with self.assertRaises(KeyboardInterrupt):
                    titles.prepare_title(directory, job, policy, judge)
                result = titles.prepare_title(directory, job, policy, judge)[0]
                self.assertEqual(result['action'], 'WEB_DEFER')
                self.assertEqual(transport.call_count, 2)
            finally:
                budget.close()
    def test_valid_warnings_are_recorded_and_failures_defer_title(self):
        for response in [reply(warnings=['角色需确认']),TimeoutError(),urllib.error.HTTPError('https://fake',401,'no',{},None)]:
            with self.subTest(kind=type(response).__name__),tempfile.TemporaryDirectory() as root:
                transport=Mock(side_effect=response) if isinstance(response,Exception) else Mock(return_value=response)
                d,j,p,b,judge=self.setup_job(root,transport)
                try:
                    row=titles.prepare_title(d,j,p,judge=judge)[0];self.assertEqual(row['action'],'WEB_DEFER' if isinstance(response,Exception) else 'TITLE_REWRITE');self.assertEqual(row['target'],{'field':'titleEn'})
                    if not isinstance(response,Exception):self.assertEqual(titles.verify_title(d,row,self.product())['warnings'],['角色需确认'])
                    if not isinstance(response,TimeoutError):self.assertEqual(transport.call_count,1)
                    if isinstance(response, urllib.error.HTTPError):
                        self.assertEqual(titles.prepare_title(d,j,p,judge=judge)[0], row)
                        transport.assert_called_once()
                finally:b.close()
    def test_permission_disabled_never_calls_model(self):
        with tempfile.TemporaryDirectory() as root:
            transport=Mock(side_effect=AssertionError('disabled'));d,j,p,b,judge=self.setup_job(root,transport,enabled=False)
            try:self.assertEqual(titles.prepare_title(d,j,p,judge=judge),[]);transport.assert_not_called()
            finally:b.close()
    def test_tampered_title_or_raw_response_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            d,j,p,b,judge=self.setup_job(root,Mock(return_value=reply()))
            try:
                row=titles.prepare_title(d,j,p,judge=judge)[0]
                with self.assertRaises(ValueError):titles.verify_title(d,dict(row,titleEn=TITLE.replace('NewAge','Other')),self.product())
                f=d/'title_generation.json';v=json.loads(f.read_text());v['calls'][0]['raw_response']=reply(TITLE.replace('NewAge','Other'));f.write_text(json.dumps(v))
                with self.assertRaises(ValueError):titles.verify_title(d,row,self.product())
            finally:b.close()

    def test_cache_hit_with_new_client_keeps_original_metrics_bytes(self):
        with tempfile.TemporaryDirectory() as root:
            d,j,p,b,judge=self.setup_job(root,Mock(return_value=reply()))
            try:
                first=titles.prepare_title(d,j,p,judge=judge);before=(d/'title_ai_metrics.json').read_bytes()
                never=Mock(side_effect=AssertionError('cached result requested again'));other=JudgeClient(b,d/'judge_cache',transport=never,retries=0)
                self.assertEqual(titles.prepare_title(d,j,p,judge=other),first);never.assert_not_called()
                self.assertEqual((d/'title_ai_metrics.json').read_bytes(),before)
            finally:b.close()
    def test_real_request_shape_uses_text_messages_and_project_model_settings(self):
        with tempfile.TemporaryDirectory() as root:
            d,j,p,b,judge=self.setup_job(root,None)
            try:
                response=Mock();response.__enter__=Mock(return_value=response);response.__exit__=Mock();response.read=Mock(return_value=json.dumps(reply()).encode())
                with patch.dict('os.environ',{'VLM_API_KEY':'FAKE_KEY'}),patch('mye_c_automation.ai_judge.client._open_model_request',return_value=response) as opened:
                    titles.prepare_title(d,j,p,judge=judge)
                request=opened.call_args.args[0];body=json.loads(request.data)
                self.assertEqual(body['messages'],titles.make_messages(self.product(),7));self.assertEqual(body['response_format'],{'type':'json_object'});self.assertEqual(body['max_tokens'],judge.max_output_tokens)
                self.assertEqual(request.get_header('Authorization'),'Bearer FAKE_KEY')
            finally:b.close()
