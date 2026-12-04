"""Exercise the Remote controls against a loopback OpenAI-compatible server."""

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from threading import Event, Thread

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QComboBox, QLineEdit, QToolTip

from auto_captioning.remote_endpoints import first_model_catalog_url, remote_completion_urls
from qt_test_helpers import APP, dispose_widget, pump
from utils.enums import CaptionDevice
from utils.settings import settings
from widgets.auto_captioner import CaptionSettingsForm
from widgets.remote_model_picker import RemoteModelPicker


@pytest.fixture
def model_server():
    requests = Queue()
    release_old_response = Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_json(self, status, body):
            payload = json.dumps(body).encode()
            try:
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except ConnectionError:
                pass  # The picker can cancel an in-flight request.

        def do_GET(self):
            requests.put(('GET', self.path, self.headers.get('Authorization'), None))
            if self.path.startswith('/slow/'):
                release_old_response.wait(5)
                self.send_json(200, {'data': [{'id': 'stale-model'}]})
            elif self.path.startswith('/unavailable/'):
                self.send_json(404, {'error': 'Catalog unavailable'})
            else:
                self.send_json(200, {'data': [
                    {'id': 'vendor/new-model'},
                    {'id': 'a-model-' + 'x' * 100},
                    {'id': 'vendor/new-model'},
                    {'id': None},
                ]})

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.put(('POST', self.path, self.headers.get('Authorization'), payload))
            self.send_json(200, {'choices': [{'message': {'content': 'A blue jacket.'}}]})

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', requests, release_old_response
        finally:
            release_old_response.set()
            server.shutdown()
            worker.join()


def request_from(queue):
    pump(lambda: not queue.empty())
    return queue.get_nowait()


def assert_caption_uses_selected_model(caption_settings, requests):
    caption_settings.update(device=CaptionDevice.CPU.value, caption_start='', api_timeout_seconds=10)
    # Exercise the concrete adapter without importing its ML dependencies into
    # the process that runs the startup import checks.
    script = """
import json
import sys
from types import SimpleNamespace
from auto_captioning.models.remote import RemoteGen

thread = SimpleNamespace(parent=lambda: None, tag_separator=', ',
                         record_generation_metrics=lambda *_: None)
model = RemoteGen(thread, json.load(sys.stdin))
caption, console = model.generate_caption({'frames_b64': ['dGVzdA==']}, 'Describe this image.')
assert caption == 'A blue jacket.', console
"""
    result = subprocess.run(
        [sys.executable, '-c', script],
        cwd=Path(__file__).resolve().parents[1] / 'taggui',
        input=json.dumps(caption_settings), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    method, path, auth, payload = request_from(requests)
    assert (method, path, auth) == ('POST', '/v1/chat/completions', 'Bearer test-token')
    assert payload['model'] == 'vendor/new-model'


def test_model_list_uses_the_first_completion_urls_base_and_query():
    assert remote_completion_urls('http://host; https://next/v1/ ; http://other/v1/chat/completions') == [
        'http://host/v1/chat/completions',
        'https://next/v1/chat/completions',
        'http://other/v1/chat/completions',
    ]
    assert first_model_catalog_url(
        'https://host/openai/v1/chat/completions?version=1; http://next',
    ) == 'https://host/openai/v1/models?version=1'


@pytest.mark.parametrize('mode', ['classic', 'compact'])
def test_model_picker_round_trip_and_fallback(mode, model_server):
    assert Path(settings.fileName()).resolve() == Path(os.environ['TAGGUI_SETTINGS_PATH']).resolve()
    base_url, requests, release_old_response = model_server
    saved = {key: settings.value(key) for key in settings.allKeys()}
    settings.setValue('api_model', 'manual-model')
    form = CaptionSettingsForm(use_compact_style=(mode == 'compact'))
    form.model_combo_box.setCurrentText('Remote')
    page = form.build_page(mode)
    try:
        page.resize(450, 780)
        page.show()
        APP.processEvents()
        picker = form.api_model_picker
        combo = picker.model_combo
        refresh = picker.refresh_button
        assert picker.isVisible() and combo.currentText() == 'manual-model'

        form.remote_address_line_edit.setEditText(f'{base_url}/slow/v1')
        form.api_key_line_edit.setText('test-token')
        APP.processEvents()
        assert requests.empty()
        QTest.mouseClick(refresh, Qt.MouseButton.LeftButton)
        assert not refresh.isEnabled() and refresh.text() == 'Loading…'
        assert request_from(requests)[:3] == ('GET', '/slow/v1/models', 'Bearer test-token')

        form.remote_address_line_edit.setEditText(f'{base_url}/v1; {base_url}/other/v1')
        assert combo.count() == 0 and refresh.isEnabled()
        QTest.mouseClick(refresh, Qt.MouseButton.LeftButton)
        assert request_from(requests)[:3] == ('GET', '/v1/models', 'Bearer test-token')
        release_old_response.set()
        pump(lambda: combo.count() == 2)
        assert combo.currentText() == 'manual-model'
        assert settings.value('api_model') == 'manual-model'
        assert combo.findText('stale-model') == -1
        QToolTip.hideText()

        combo.showPopup()
        popup = combo.view()
        row = combo.model().index(combo.findText('vendor/new-model'), 0)
        QTest.mouseClick(popup.viewport(), Qt.MouseButton.LeftButton, pos=popup.visualRect(row).center())
        assert form.get_caption_settings()['api_model'] == 'vendor/new-model'
        assert settings.value('api_model') == 'vendor/new-model'

        if mode == 'compact':
            assert_caption_uses_selected_model(form.get_caption_settings(), requests)

        form.remote_address_line_edit.setEditText(f'{base_url}/unavailable/v1/chat/completions')
        APP.processEvents()
        geometry_before = picker.geometry()
        QTest.mouseClick(refresh, Qt.MouseButton.LeftButton)
        assert request_from(requests)[1] == '/unavailable/v1/models'
        pump(lambda: 'HTTP 404' in refresh.toolTip())
        assert picker.geometry() == geometry_before
        assert combo.count() == 0 and combo.currentText() == 'vendor/new-model'
        combo.lineEdit().setText('another-manual-model')
        assert form.get_caption_settings()['api_model'] == 'another-manual-model'
        combo.lineEdit().setText('another-manual-model')
        assert form.get_caption_settings()['api_model'] == 'another-manual-model'
        form.model_combo_box.setCurrentText('SmilingWolf/wd-vit-tagger-v3')
        assert picker.isHidden()
    finally:
        QToolTip.hideText()
        dispose_widget(page)
        for key in settings.allKeys():
            if key not in saved:
                settings.remove(key)
        for key, value in saved.items():
            if settings.value(key) != value:
                settings.setValue(key, value)


def test_destroying_a_picker_with_a_pending_reply_leaves_other_pickers_usable(model_server):
    assert Path(settings.fileName()).resolve() == Path(os.environ['TAGGUI_SETTINGS_PATH']).resolve()
    base_url, requests, release_old_response = model_server
    first_address = QComboBox()
    first_address.setEditable(True)
    first_address.setEditText(f'{base_url}/slow/v1')
    second_address = QComboBox()
    second_address.setEditable(True)
    second_address.setEditText(f'{base_url}/v1')
    key = QLineEdit()
    first = RemoteModelPicker(first_address, key)
    second = RemoteModelPicker(second_address, key)
    try:
        first.refresh_button.click()
        assert request_from(requests)[1] == '/slow/v1/models'
        dispose_widget(first)
        first = None
        release_old_response.set()

        second.refresh_button.click()
        assert request_from(requests)[1] == '/v1/models'
        pump(lambda: second.model_combo.count() == 2)
        assert second.model_combo.findText('stale-model') == -1
    finally:
        if first is not None:
            dispose_widget(first)
        dispose_widget(second)
        dispose_widget(first_address)
        dispose_widget(second_address)
        dispose_widget(key)
