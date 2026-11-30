"""Offline recipient resolution and SMTP envelope/uncertainty coverage."""
from email.message import EmailMessage
import smtplib
import unittest
from unittest.mock import Mock, patch

from hkipo.delivery import (BeforeArticleDelivery, DeliveryError, email_recipients,
                            recipient_header, recipient_target, smtp_send)


class EmailRecipientsTests(unittest.TestCase):
    def test_configured_list_deduplicates_and_explicit_target_overrides(self):
        cfg = {'recipients': ['author@example.test', 'reader@example.test', 'AUTHOR@example.test']}
        recipients = email_recipients(cfg)
        self.assertEqual(recipients, ['author@example.test', 'reader@example.test'])
        self.assertEqual(recipient_target(recipients), recipients)
        self.assertEqual(recipient_header(recipients), 'author@example.test, reader@example.test')
        explicit = email_recipients(cfg, 'override@example.test')
        self.assertEqual(recipient_target(explicit), 'override@example.test')

    def test_invalid_configuration_fails_before_any_smtp_connection(self):
        message = EmailMessage()
        for invalid in ([], ['valid@example.test', 'bad'], ['reader@example.test\nBcc: bad@example.test'],
                        'a@example.test,b@example.test', {'address': 'a@example.test'}, [''],
                        ['a\x00@example.test'], ['a\x1f@example.test'], ['a\x7f@example.test'],
                        ['"a"@example.test'], ['a\\b@example.test'], ['a(comment)@example.test']):
            with self.subTest(value=invalid), patch('hkipo.delivery.smtplib.SMTP_SSL') as connection:
                with self.assertRaises(DeliveryError):
                    smtp_send({}, message, invalid)
                connection.assert_not_called()

    def test_explicit_empty_config_is_invalid_instead_of_using_default(self):
        with patch('hkipo.delivery.DEFAULT_RECIPIENT', 'fallback@example.test'):
            with self.assertRaises(DeliveryError):
                email_recipients({'recipients': []})
            self.assertEqual(email_recipients({}), ['fallback@example.test'])

    def test_single_recipient_keeps_string_adapter_and_list_envelope(self):
        cfg = dict(smtp_host='smtp.example.test', smtp_port=465,
                   user='author@example.test', password='fixture-password',
                   recipients=['reader@example.test'])
        recipients = email_recipients(cfg)
        self.assertEqual(recipient_target(recipients), 'reader@example.test')
        self.assertEqual(recipient_header(recipients), 'reader@example.test')
        smtp = Mock()
        smtp.sendmail.return_value = {}
        with patch('hkipo.delivery.smtplib.SMTP_SSL') as connection:
            connection.return_value.__enter__.return_value = smtp
            self.assertTrue(smtp_send(cfg, self.message(), recipient_target(recipients))['smtp_accepted'])
        self.assertEqual(smtp.sendmail.call_args.args[1], ['reader@example.test'])

    def message(self):
        message = EmailMessage()
        message['Message-ID'] = '<recipients@example.test>'
        message.set_content('离线测试正文')
        return message

    def test_smtp_delivers_one_message_to_every_envelope_recipient(self):
        cfg = dict(smtp_host='smtp.example.test', smtp_port=465,
                   user='author@example.test', password='fixture-password')
        recipients = ['author@example.test', 'reader@example.test']
        smtp = Mock()
        smtp.sendmail.return_value = {}
        with patch('hkipo.delivery.smtplib.SMTP_SSL') as connection:
            connection.return_value.__enter__.return_value = smtp
            receipt = smtp_send(cfg, self.message(), recipients)
        self.assertTrue(receipt['smtp_accepted'])
        self.assertEqual(smtp.sendmail.call_args.args[1], recipients)
        self.assertEqual(smtp.sendmail.call_count, 1)

    def test_partial_refusal_is_uncertain_and_total_refusal_is_unsent(self):
        cfg = dict(smtp_host='smtp.example.test', smtp_port=465,
                   user='author@example.test', password='fixture-password')
        recipients = ['author@example.test', 'reader@example.test']
        smtp = Mock()
        smtp.sendmail.return_value = {'reader@example.test': (550, b'fixture refusal')}
        with patch('hkipo.delivery.smtplib.SMTP_SSL') as connection:
            connection.return_value.__enter__.return_value = smtp
            with self.assertRaises(DeliveryError) as caught:
                smtp_send(cfg, self.message(), recipients)
            self.assertNotIsInstance(caught.exception, BeforeArticleDelivery)
            smtp.sendmail.side_effect = smtplib.SMTPRecipientsRefused(
                {address: (550, b'fixture refusal') for address in recipients})
            with self.assertRaises(BeforeArticleDelivery):
                smtp_send(cfg, self.message(), recipients)


if __name__ == '__main__':
    unittest.main()
