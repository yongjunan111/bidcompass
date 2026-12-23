from __future__ import annotations

import json
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, SimpleTestCase

from g2b.management.commands.fetch_announcements import Command as AnnouncementCommand
from g2b.models import BidAnnouncement, BidApiPrelimPrice, BidContract
from g2b.services.api_control import ApiRateLimitError
from g2b.services.g2b_construction_sync import (
    PLACEHOLDER_CONTRACT_NO,
    PLACEHOLDER_PRELIM_SEQUENCE,
)
from g2b.services.raw_storage import write_json_atomic


class AtomicRawStorageTests(SimpleTestCase):
    def test_failed_write_keeps_previous_complete_json(self):
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / 'raw.json'
            write_json_atomic(path, {'version': 1})

            def fail_after_partial(payload, handle, **kwargs):
                handle.write('{"partial":')
                raise OSError('disk full')

            with patch(
                'g2b.services.raw_storage.json.dump',
                side_effect=fail_after_partial,
            ):
                with self.assertRaises(OSError):
                    write_json_atomic(path, {'version': 2})

            self.assertEqual(
                json.loads(path.read_text(encoding='utf-8')),
                {'version': 1},
            )
            self.assertEqual(list(path.parent.glob('.*.tmp')), [])

    def test_written_raw_file_is_owner_only(self):
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / 'raw.json'
            write_json_atomic(path, {'ok': True})

            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class AnnouncementInputTransactionTests(TestCase):
    def test_empty_a_check_is_not_repeated_after_base_rate_limit(self):
        announcement = BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000901',
            bid_ntce_ord='000',
            presume_price=500_000_000,
            service_scope_confirmed=True,
            a_value_status='pending',
            base_amount_status='pending',
        )
        notice_item = {
            'bidNtceNo': announcement.bid_ntce_no,
            'bidNtceOrd': announcement.bid_ntce_ord,
        }

        with patch(
            'g2b.management.commands.fetch_announcements.fetch_construction_a_value',
            return_value=None,
        ) as fetch_a, patch(
            'g2b.management.commands.fetch_announcements.fetch_construction_base_amount',
            side_effect=[ApiRateLimitError('호출 한도 초과'), None],
        ), patch(
            'g2b.management.commands.fetch_announcements.time.sleep',
        ):
            with self.assertRaises(ApiRateLimitError):
                AnnouncementCommand()._collect_a_values_and_base_amounts(
                    [notice_item]
                )

            announcement.refresh_from_db()
            self.assertEqual(announcement.a_value_status, 'checked_missing')
            self.assertIsNotNone(announcement.a_value_checked_at)
            self.assertEqual(announcement.base_amount_status, 'pending')

            AnnouncementCommand()._collect_a_values_and_base_amounts(
                [notice_item]
            )

        fetch_a.assert_called_once_with(
            announcement.bid_ntce_no,
            announcement.bid_ntce_ord,
        )

    def test_retry_command_does_not_repeat_empty_a_after_base_rate_limit(self):
        announcement = BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000902',
            bid_ntce_ord='000',
            presume_price=500_000_000,
            service_scope_confirmed=True,
            a_value_status='pending',
            base_amount_status='pending',
        )
        BidContract.objects.create(
            bid_ntce_no=announcement.bid_ntce_no,
            bid_ntce_ord=announcement.bid_ntce_ord,
            contract_no=PLACEHOLDER_CONTRACT_NO,
            procurement_type='공사',
            win_method='적격심사',
            openg_date='20990101',
        )

        with patch(
            'g2b.management.commands.retry_pending_inputs.fetch_construction_a_value',
            return_value=None,
        ) as fetch_a, patch(
            'g2b.management.commands.retry_pending_inputs.fetch_construction_base_amount',
            side_effect=[ApiRateLimitError('호출 한도 초과'), None],
        ), patch(
            'g2b.management.commands.retry_pending_inputs.time.sleep',
        ):
            with self.assertRaises(ApiRateLimitError):
                call_command('retry_pending_inputs', '--limit=10')

            announcement.refresh_from_db()
            self.assertEqual(announcement.a_value_status, 'checked_missing')
            self.assertIsNotNone(announcement.a_value_checked_at)
            self.assertEqual(announcement.base_amount_status, 'pending')

            call_command('retry_pending_inputs', '--limit=10')

        fetch_a.assert_called_once_with(
            announcement.bid_ntce_no,
            announcement.bid_ntce_ord,
        )

    def test_row_write_failure_does_not_leave_confirmed_status(self):
        announcement = BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000900',
            bid_ntce_ord='000',
            presume_price=500_000_000,
            service_scope_confirmed=True,
            a_value_status='pending',
            base_amount_status='confirmed',
        )
        BidApiPrelimPrice.objects.create(
            bid_ntce_no=announcement.bid_ntce_no,
            bid_ntce_ord=announcement.bid_ntce_ord,
            sequence_no=PLACEHOLDER_PRELIM_SEQUENCE,
            base_amount=500_000_000,
            basis_planned_price=0,
            planned_price=0,
            draw_count=0,
            is_drawn=False,
        )
        notice_item = {
            'bidNtceNo': announcement.bid_ntce_no,
            'bidNtceOrd': announcement.bid_ntce_ord,
        }
        a_value_item = {
            **notice_item,
            'npnInsrprm': '1000',
        }

        with patch(
            'g2b.management.commands.fetch_announcements.fetch_construction_a_value',
            return_value=a_value_item,
        ), patch(
            'g2b.management.commands.fetch_announcements.bulk_upsert',
            side_effect=RuntimeError('DB write failed'),
        ), patch(
            'g2b.management.commands.fetch_announcements.time.sleep',
        ):
            with self.assertRaises(RuntimeError):
                AnnouncementCommand()._collect_a_values_and_base_amounts(
                    [notice_item]
                )

        announcement.refresh_from_db()
        self.assertEqual(announcement.a_value_status, 'pending')
        self.assertEqual(announcement.base_amount_status, 'confirmed')
