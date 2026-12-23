from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from django.test import SimpleTestCase
from django.core.management.base import CommandError

from g2b.management.commands.collect_bid_api_data import (
    Command as CollectApiCommand,
    collection_is_terminal,
)
from g2b.management.commands.retry_pending_inputs import should_retry_input
from g2b.services.api_control import (
    ApiBudgetExceeded,
    ApiBudgetStateError,
    ApiRateLimitError,
    ApiRequestError,
    DailyApiCallBudget,
    KST,
    mask_sensitive_text,
)
from g2b.services.g2b_construction_client import (
    BID_INFO_BASE,
    fetch_construction_a_value,
    fetch_construction_base_amount,
    fetch_construction_prelim_prices,
    fetch_paged_items,
    request_json,
)


A_OPERATION = 'getBidPblancListBidPrceCalclAInfo'
BASE_OPERATION = 'getBidPblancListInfoCnstwkBsisAmount'


class PersistentApiBudgetTests(SimpleTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state_path = Path(self.temp_dir.name) / 'daily_calls.json'
        self.now = datetime(2026, 8, 30, 9, 0, tzinfo=KST)

    def budget(self, *, service_limit=10, operation_limit=10, now=None):
        return DailyApiCallBudget(
            state_path=self.state_path,
            service_limits={'bid_public': service_limit},
            operation_limits={A_OPERATION: operation_limit},
            now=now or (lambda: self.now),
        )

    def test_budget_survives_new_process_object_and_blocks_status_reset_retry(self):
        first_process = self.budget(service_limit=2, operation_limit=2)
        first_process.reserve(base_url=BID_INFO_BASE, operation=A_OPERATION)
        first_process.reserve(base_url=BID_INFO_BASE, operation=A_OPERATION)

        # DB 상태가 confirmed에서 pending으로 잘못 돌아가 새 프로세스가 재시도해도
        # 파일 카운터는 남아 있어서 세 번째 HTTP 요청은 예약되지 않는다.
        restarted_process = self.budget(service_limit=2, operation_limit=2)
        with self.assertRaises(ApiBudgetExceeded):
            restarted_process.reserve(base_url=BID_INFO_BASE, operation=A_OPERATION)

        snapshot = restarted_process.snapshot()
        self.assertEqual(snapshot['services']['bid_public'], 2)
        self.assertEqual(snapshot['operations'][f'bid_public:{A_OPERATION}'], 2)

    def test_operation_budget_is_independent_of_service_budget(self):
        budget = self.budget(service_limit=10, operation_limit=1)
        budget.reserve(base_url=BID_INFO_BASE, operation=A_OPERATION)

        with self.assertRaises(ApiBudgetExceeded):
            budget.reserve(base_url=BID_INFO_BASE, operation=A_OPERATION)

        snapshot = budget.snapshot()
        self.assertEqual(snapshot['services']['bid_public'], 1)

    def test_a_and_base_share_one_service_budget(self):
        budget = DailyApiCallBudget(
            state_path=self.state_path,
            service_limits={'bid_public': 1},
            operation_limits={A_OPERATION: 10, BASE_OPERATION: 10},
            now=lambda: self.now,
        )
        budget.reserve(base_url=BID_INFO_BASE, operation=A_OPERATION)

        with self.assertRaises(ApiBudgetExceeded):
            budget.reserve(base_url=BID_INFO_BASE, operation=BASE_OPERATION)

    def test_kst_date_rollover_starts_a_new_budget(self):
        clock = [self.now]
        budget = self.budget(
            service_limit=1,
            operation_limit=1,
            now=lambda: clock[0],
        )
        budget.reserve(base_url=BID_INFO_BASE, operation=A_OPERATION)
        clock[0] += timedelta(days=1)

        budget.reserve(base_url=BID_INFO_BASE, operation=A_OPERATION)

        snapshot = budget.snapshot()
        self.assertEqual(snapshot['date'], '2026-08-31')
        self.assertEqual(snapshot['services']['bid_public'], 1)

    def test_corrupt_budget_file_fails_closed(self):
        self.state_path.write_text('{not-json', encoding='utf-8')
        budget = self.budget()

        with self.assertRaises(ApiBudgetStateError):
            budget.reserve(base_url=BID_INFO_BASE, operation=A_OPERATION)


class ControlledRequestTests(SimpleTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state_path = Path(self.temp_dir.name) / 'daily_calls.json'
        self.budget = DailyApiCallBudget(
            state_path=self.state_path,
            service_limits={'bid_public': 10},
            operation_limits={A_OPERATION: 10, BASE_OPERATION: 10},
            now=lambda: datetime(2026, 8, 30, 11, 0, tzinfo=KST),
        )
        self.secret = 'REAL+SERVICE/KEY=='

    def response(self, status_code, *, data=None, headers=None):
        return httpx.Response(
            status_code,
            json=data,
            headers=headers,
            request=httpx.Request('GET', 'https://example.test'),
        )

    def test_429_backs_off_then_blocks_later_calls_before_http(self):
        client = MagicMock()
        client.get.return_value = self.response(
            429,
            data={'error': 'limited'},
            headers={'Retry-After': '7'},
        )

        with patch.dict(os.environ, {'API_KEY': self.secret}), patch(
            'g2b.services.api_control.time.sleep',
        ) as sleep_mock:
            with self.assertRaises(ApiRateLimitError):
                request_json(
                    base_url=BID_INFO_BASE,
                    operation=A_OPERATION,
                    params={'bidNtceNo': 'A001'},
                    client=client,
                    api_budget=self.budget,
                )

            restarted_budget = DailyApiCallBudget(
                state_path=self.state_path,
                service_limits={'bid_public': 10},
                operation_limits={A_OPERATION: 10, BASE_OPERATION: 10},
                now=lambda: datetime(2026, 8, 30, 11, 1, tzinfo=KST),
            )
            with self.assertRaises(ApiRateLimitError):
                request_json(
                    base_url=BID_INFO_BASE,
                    operation=BASE_OPERATION,
                    params={'bidNtceNo': 'A002'},
                    client=client,
                    api_budget=restarted_budget,
                )

        sleep_mock.assert_called_once_with(7)
        self.assertEqual(client.get.call_count, 1)
        saved = self.state_path.read_text(encoding='utf-8')
        self.assertNotIn(self.secret, saved)
        self.assertIn('bid_public', json.loads(saved)['blocked'])

    def test_http_200_rate_limit_body_also_blocks(self):
        client = MagicMock()
        client.get.return_value = self.response(
            200,
            data={
                'response': {
                    'header': {
                        'resultCode': '22',
                        'resultMsg': 'LIMITED NUMBER OF SERVICE REQUESTS EXCEEDS',
                    },
                },
            },
            headers={'Retry-After': '1'},
        )

        with patch.dict(os.environ, {'API_KEY': self.secret}), patch(
            'g2b.services.api_control.time.sleep',
        ):
            with self.assertRaises(ApiRateLimitError):
                request_json(
                    base_url=BID_INFO_BASE,
                    operation=A_OPERATION,
                    params={},
                    client=client,
                    api_budget=self.budget,
                )

        self.assertIn('bid_public', self.budget.snapshot()['blocked'])

    def test_http_200_nonzero_api_error_is_not_treated_as_empty_success(self):
        client = MagicMock()
        client.get.return_value = self.response(
            200,
            data={
                'response': {
                    'header': {
                        'resultCode': '30',
                        'resultMsg': 'SERVICE KEY IS NOT REGISTERED ERROR',
                    },
                    'body': {'items': []},
                },
            },
        )

        with patch.dict(os.environ, {'API_KEY': self.secret}):
            with self.assertRaises(ApiRequestError) as caught:
                request_json(
                    base_url=BID_INFO_BASE,
                    operation=A_OPERATION,
                    params={},
                    client=client,
                    api_budget=self.budget,
                )

        self.assertIn('(30)', str(caught.exception))
        self.assertNotIn(self.secret, str(caught.exception))

    def test_http_200_blank_or_null_result_code_is_not_empty_success(self):
        for result_code in ('', '   ', None):
            with self.subTest(result_code=result_code):
                client = MagicMock()
                client.get.return_value = self.response(
                    200,
                    data={
                        'response': {
                            'header': {
                                'resultCode': result_code,
                                'resultMsg': '',
                            },
                            'body': {'items': [], 'totalCount': 0},
                        },
                    },
                )

                with patch.dict(os.environ, {'API_KEY': self.secret}):
                    with self.assertRaises(ApiRequestError) as caught:
                        request_json(
                            base_url=BID_INFO_BASE,
                            operation=A_OPERATION,
                            params={},
                            client=client,
                            api_budget=self.budget,
                        )

                self.assertIn('resultCode', str(caught.exception))

    def test_caller_supplied_service_key_is_removed(self):
        client = MagicMock()
        client.get.return_value = self.response(
            200,
            data={
                'response': {
                    'header': {'resultCode': '00', 'resultMsg': 'OK'},
                    'body': {'items': []},
                },
            },
        )

        with patch.dict(os.environ, {'API_KEY': self.secret}):
            request_json(
                base_url=BID_INFO_BASE,
                operation=A_OPERATION,
                params={'ServiceKey': 'SHOULD_NOT_BE_USED', 'bidNtceNo': 'A001'},
                client=client,
                api_budget=self.budget,
            )

        sent_params = client.get.call_args.kwargs['params']
        self.assertEqual(sent_params['ServiceKey'], self.secret)
        self.assertNotIn('SHOULD_NOT_BE_USED', sent_params.values())

    def test_http_200_without_standard_header_is_not_empty_success(self):
        client = MagicMock()
        client.get.return_value = self.response(
            200,
            data={'response': {'body': {'items': []}}},
        )

        with patch.dict(os.environ, {'API_KEY': self.secret}):
            with self.assertRaises(ApiRequestError) as caught:
                request_json(
                    base_url=BID_INFO_BASE,
                    operation=A_OPERATION,
                    params={},
                    client=client,
                    api_budget=self.budget,
                )

        self.assertIn('resultCode 없음', str(caught.exception))

    def test_httpx_exception_does_not_expose_key_or_url(self):
        request = httpx.Request(
            'GET',
            f'https://example.test/api?ServiceKey={self.secret}',
        )
        client = MagicMock()
        client.get.side_effect = httpx.ReadTimeout(
            f'timed out: {request.url}',
            request=request,
        )

        with patch.dict(os.environ, {'API_KEY': self.secret}):
            with self.assertRaises(ApiRequestError) as caught:
                request_json(
                    base_url=BID_INFO_BASE,
                    operation=A_OPERATION,
                    params={},
                    client=client,
                    api_budget=self.budget,
                )

        self.assertNotIn(self.secret, str(caught.exception))
        self.assertNotIn('ServiceKey=', str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def test_mask_sensitive_text_covers_url_and_plain_error(self):
        message = (
            f'https://example.test/path?ServiceKey={self.secret}&x=1 '
            f'API_KEY={self.secret}'
        )
        masked = mask_sensitive_text(message)

        self.assertNotIn(self.secret, masked)
        self.assertGreaterEqual(masked.count('[REDACTED]'), 2)


class PagedResponseValidationTests(SimpleTestCase):
    @staticmethod
    def response(items, total_count_marker=...):
        body = {'items': {'item': items}}
        if total_count_marker is not ...:
            body['totalCount'] = total_count_marker
        return {
            'response': {
                'header': {'resultCode': '00', 'resultMsg': 'OK'},
                'body': body,
            },
        }

    def test_nonempty_page_requires_positive_total_count(self):
        for total_count in (..., 0, '0'):
            with self.subTest(total_count=total_count), patch(
                'g2b.services.g2b_construction_client.request_json',
                return_value=self.response([{'id': 1}], total_count),
            ):
                with self.assertRaises(ApiRequestError):
                    fetch_paged_items(
                        base_url=BID_INFO_BASE,
                        operation=A_OPERATION,
                        params={},
                    )

    def test_empty_page_requires_explicit_zero_total_count(self):
        for total_count in (..., None, ''):
            with self.subTest(total_count=total_count), patch(
                'g2b.services.g2b_construction_client.request_json',
                return_value=self.response([], total_count),
            ):
                with self.assertRaises(ApiRequestError):
                    fetch_paged_items(
                        base_url=BID_INFO_BASE,
                        operation=A_OPERATION,
                        params={},
                    )

        for total_count in (0, '0', ' 0 '):
            with self.subTest(total_count=total_count), patch(
                'g2b.services.g2b_construction_client.request_json',
                return_value=self.response([], total_count),
            ):
                self.assertEqual(
                    fetch_paged_items(
                        base_url=BID_INFO_BASE,
                        operation=A_OPERATION,
                        params={},
                    ),
                    [],
                )

    def test_total_count_rejects_boolean_and_fraction(self):
        for total_count in (True, False, 1.0, 1.5):
            with self.subTest(total_count=total_count), patch(
                'g2b.services.g2b_construction_client.request_json',
                return_value=self.response([], total_count),
            ):
                with self.assertRaises(ApiRequestError):
                    fetch_paged_items(
                        base_url=BID_INFO_BASE,
                        operation=A_OPERATION,
                        params={},
                    )

    def test_page_items_cannot_exceed_total_count(self):
        with patch(
            'g2b.services.g2b_construction_client.request_json',
            return_value=self.response([{'id': 1}, {'id': 2}], 1),
        ):
            with self.assertRaises(ApiRequestError) as caught:
                fetch_paged_items(
                    base_url=BID_INFO_BASE,
                    operation=A_OPERATION,
                    params={},
                )

        self.assertIn('2/1', str(caught.exception))

    def test_empty_page_before_total_count_is_an_error(self):
        with patch(
            'g2b.services.g2b_construction_client.request_json',
            side_effect=[
                self.response([{'id': 1}], 2),
                self.response([], 2),
            ],
        ), patch('g2b.services.g2b_construction_client.time.sleep'):
            with self.assertRaises(ApiRequestError) as caught:
                fetch_paged_items(
                    base_url=BID_INFO_BASE,
                    operation=A_OPERATION,
                    params={},
                    page_size=1,
                )

        self.assertIn('1/2', str(caught.exception))

    def test_increasing_total_count_does_not_truncate_later_pages(self):
        with patch(
            'g2b.services.g2b_construction_client.request_json',
            side_effect=[
                self.response([{'id': 1}], 2),
                self.response([{'id': 2}], 3),
                self.response([{'id': 3}], 3),
            ],
        ), patch('g2b.services.g2b_construction_client.time.sleep'):
            items = fetch_paged_items(
                base_url=BID_INFO_BASE,
                operation=A_OPERATION,
                params={},
                page_size=1,
            )

        self.assertEqual([item['id'] for item in items], [1, 2, 3])

    def test_resume_keeps_saved_total_when_next_page_claims_zero(self):
        initial_items = [{'id': index} for index in range(100)]
        with patch(
            'g2b.services.g2b_construction_client.request_json',
            return_value=self.response([], 0),
        ):
            with self.assertRaises(ApiRequestError) as caught:
                fetch_paged_items(
                    base_url=BID_INFO_BASE,
                    operation=A_OPERATION,
                    params={},
                    page_size=100,
                    start_page=2,
                    initial_items=initial_items,
                    initial_total_count=250,
                )

        self.assertIn('100/250', str(caught.exception))

    def test_exact_helpers_reject_empty_page_with_positive_total(self):
        cases = (
            (fetch_construction_a_value, ('A001', '000')),
            (fetch_construction_base_amount, ('A001', '000')),
            (fetch_construction_prelim_prices, ('A001', '000')),
        )
        for helper, args in cases:
            with self.subTest(helper=helper.__name__), patch(
                'g2b.services.g2b_construction_client.request_json',
                return_value=self.response([], 1),
            ):
                with self.assertRaises(ApiRequestError):
                    helper(*args)

    def test_exact_helpers_reject_mismatched_notice_key(self):
        cases = (
            (fetch_construction_a_value, ('A001', '000')),
            (fetch_construction_base_amount, ('A001', '000')),
            (fetch_construction_prelim_prices, ('A001', '000')),
        )
        for helper, args in cases:
            with self.subTest(helper=helper.__name__), patch(
                'g2b.services.g2b_construction_client.request_json',
                return_value=self.response(
                    [{'bidNtceNo': 'OTHER', 'bidNtceOrd': '000'}],
                    1,
                ),
            ):
                with self.assertRaises(ApiRequestError):
                    helper(*args)

        with patch(
            'g2b.services.g2b_construction_client.request_json',
            return_value=self.response(
                [{'bidNtceNo': 'A001', 'bidNtceOrd': '999'}],
                1,
            ),
        ):
            with self.assertRaises(ApiRequestError):
                fetch_construction_prelim_prices('A001', '000')

    def test_a_and_base_helpers_filter_notice_ord_locally(self):
        cases = (
            fetch_construction_a_value,
            fetch_construction_base_amount,
        )
        for helper in cases:
            with self.subTest(helper=helper.__name__), patch(
                'g2b.services.g2b_construction_client.request_json',
                return_value=self.response([
                    {'bidNtceNo': 'A001', 'bidNtceOrd': '001'},
                    {'bidNtceNo': 'A001', 'bidNtceOrd': '000'},
                ], 2),
            ) as request_mock:
                result = helper('A001', '000')

            self.assertEqual(result['bidNtceOrd'], '000')
            self.assertNotIn(
                'bidNtceOrd',
                request_mock.call_args.kwargs['params'],
            )

    def test_a_and_base_helpers_treat_other_notice_ord_as_missing(self):
        cases = (
            fetch_construction_a_value,
            fetch_construction_base_amount,
        )
        for helper in cases:
            with self.subTest(helper=helper.__name__), patch(
                'g2b.services.g2b_construction_client.request_json',
                return_value=self.response(
                    [{'bidNtceNo': 'A001', 'bidNtceOrd': '999'}],
                    1,
                ),
            ) as request_mock:
                result = helper('A001', '000')

            self.assertIsNone(result)
            self.assertNotIn(
                'bidNtceOrd',
                request_mock.call_args.kwargs['params'],
            )

    def test_exact_helpers_fetch_later_pages_before_returning(self):
        cases = (
            (fetch_construction_a_value, ('A001', '000'), 5),
            (fetch_construction_base_amount, ('A001', '000'), 5),
            (fetch_construction_prelim_prices, ('A001', '000'), 20),
        )
        for helper, args, page_size in cases:
            items = [
                {
                    'bidNtceNo': 'A001',
                    'bidNtceOrd': '000',
                    'row': index,
                }
                for index in range(page_size + 1)
            ]
            with self.subTest(helper=helper.__name__), patch(
                'g2b.services.g2b_construction_client.request_json',
                side_effect=[
                    self.response(items[:page_size], len(items)),
                    self.response(items[page_size:], len(items)),
                ],
            ) as request_mock, patch(
                'g2b.services.g2b_construction_client.time.sleep',
            ):
                result = helper(*args)

            self.assertEqual(
                [
                    call.kwargs['params']['pageNo']
                    for call in request_mock.call_args_list
                ],
                [1, 2],
            )
            self.assertEqual(
                [
                    call.kwargs['params']['numOfRows']
                    for call in request_mock.call_args_list
                ],
                [page_size, page_size],
            )
            if helper is fetch_construction_prelim_prices:
                self.assertEqual(result, items)
            else:
                self.assertEqual(result, items[0])


class PipelineCallReductionTests(SimpleTestCase):
    def test_all_ok_empty_pairs_are_terminal(self):
        for a_status in ('ok', 'empty'):
            for prelim_status in ('ok', 'empty'):
                with self.subTest(a=a_status, prelim=prelim_status):
                    self.assertTrue(
                        collection_is_terminal(a_status, prelim_status)
                    )

        self.assertFalse(collection_is_terminal('ok', 'pending'))
        self.assertFalse(collection_is_terminal('error', 'empty'))

    def test_stage4_does_not_call_terminal_ok_empty_log(self):
        command = CollectApiCommand()
        log = SimpleNamespace(a_value_status='ok', prelim_status='empty')
        client_context = MagicMock()
        client_context.__enter__.return_value = MagicMock()

        with patch(
            'g2b.management.commands.collect_bid_api_data.BidApiCollectionLog.objects.get_or_create',
            return_value=(log, False),
        ), patch(
            'g2b.management.commands.collect_bid_api_data.httpx.Client',
            return_value=client_context,
        ), patch.object(command, '_collect_a_value') as collect_a, patch.object(
            command, '_collect_prelim',
        ) as collect_prelim:
            stats = command._collect(
                [('A001', '00')],
                'unused-key',
                900,
                False,
                False,
            )

        collect_a.assert_not_called()
        collect_prelim.assert_not_called()
        self.assertEqual(stats['api_calls'], 0)
        self.assertEqual(stats['a_skip'], 1)
        self.assertEqual(stats['p_skip'], 1)

    def test_stage4_only_calls_the_unfinished_side(self):
        command = CollectApiCommand()
        log = SimpleNamespace(a_value_status='ok', prelim_status='error')
        client_context = MagicMock()
        client_context.__enter__.return_value = MagicMock()

        with patch(
            'g2b.management.commands.collect_bid_api_data.BidApiCollectionLog.objects.get_or_create',
            return_value=(log, False),
        ), patch(
            'g2b.management.commands.collect_bid_api_data.httpx.Client',
            return_value=client_context,
        ), patch.object(command, '_collect_a_value') as collect_a, patch.object(
            command, '_collect_prelim', return_value='empty',
        ) as collect_prelim, patch(
            'g2b.management.commands.collect_bid_api_data.time.sleep',
        ):
            stats = command._collect(
                [('A001', '00')],
                'unused-key',
                900,
                False,
                False,
            )

        collect_a.assert_not_called()
        collect_prelim.assert_called_once()
        self.assertEqual(stats['api_calls'], 1)

    def test_stage4_rate_limit_becomes_nonzero_command_error(self):
        command = CollectApiCommand()
        with patch(
            'g2b.management.commands.collect_bid_api_data.PidLock.acquire',
            return_value=True,
        ), patch(
            'g2b.management.commands.collect_bid_api_data.PidLock.release',
        ), patch.object(
            command,
            '_handle_inner',
            side_effect=ApiRateLimitError(
                'HTTP 429 ServiceKey=must-not-leak',
            ),
        ):
            with self.assertRaises(CommandError) as caught:
                command.handle()

        message = str(caught.exception)
        self.assertIn('HTTP 429', message)
        self.assertNotIn('must-not-leak', message)

    def test_stage5_same_day_cooldown_and_terminal_status(self):
        today = date(2026, 8, 30)
        today_checked = datetime(2026, 8, 30, 8, 0, tzinfo=KST)
        yesterday_checked = datetime(2026, 8, 29, 8, 0, tzinfo=KST)

        self.assertTrue(should_retry_input('pending', today_checked, today))
        self.assertFalse(
            should_retry_input('checked_missing', today_checked, today)
        )
        self.assertTrue(
            should_retry_input('checked_missing', yesterday_checked, today)
        )
        self.assertTrue(should_retry_input('pending', None, today))
        self.assertFalse(should_retry_input('confirmed', None, today))
