"""Editable Remote model field with on-demand server discovery."""

import json

from PySide6.QtCore import QSignalBlocker, QUrl
from PySide6.QtWidgets import QBoxLayout, QComboBox, QHBoxLayout, QLineEdit, QPushButton, QToolTip, QWidget

from auto_captioning.remote_endpoints import first_model_catalog_url
from utils.settings import settings
from utils.settings_widgets import FocusedScrollSettingsComboBox


class RemoteModelPicker(QWidget):
    _REFRESH_HINT = 'Load available model IDs from the first configured endpoint.'

    def __init__(self, endpoint_edit: QComboBox, api_key_edit: QLineEdit):
        super().__init__()
        self._endpoint_edit = endpoint_edit
        self._api_key_edit = api_key_edit
        self._network = None
        self._reply = None

        self.model_combo = FocusedScrollSettingsComboBox(
            key='api_model', default='gemini-3-flash-preview',
        )
        self.model_combo.setEditable(True)
        self.model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.model_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon,
        )
        self.model_combo.setEditText(settings.value('api_model', type=str))
        self.model_combo.setToolTip('Choose a model ID or enter one manually.')
        self.model_combo.setAccessibleName('API model name')
        self.setFocusProxy(self.model_combo)
        self.refresh_button = QPushButton('Loading…')
        self.refresh_button.setText('Refresh')
        self.refresh_button.setAccessibleName('Refresh remote models')
        self.refresh_button.setToolTip(self._REFRESH_HINT)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.model_combo, 1)
        layout.addWidget(self.refresh_button)

        self.refresh_button.clicked.connect(self._refresh)
        endpoint_edit.currentTextChanged.connect(self._reset_catalog)
        api_key_edit.textChanged.connect(self._reset_catalog)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Keep enough room to edit a model ID, even with the longer loading label.
        button = self.refresh_button
        metrics = button.fontMetrics()
        needed = max(metrics.horizontalAdvance(label) for label in ('Loading…', 'Refresh'))
        button.setMinimumWidth(min(self.width(), needed + 20))
        inline = self.width() >= needed + 20 + self.layout().spacing() + metrics.horizontalAdvance('M' * 10)
        self.layout().setDirection(QBoxLayout.LeftToRight if inline else QBoxLayout.TopToBottom)

    def _reset_catalog(self):
        reply, self._reply = self._reply, None
        if reply is not None:
            reply.abort()
        self._set_models([])
        self._set_refreshing(False)
        self.refresh_button.setToolTip(self._REFRESH_HINT)

    def _set_models(self, model_ids: list[str]):
        combo = self.model_combo
        current_text = combo.currentText()
        with QSignalBlocker(combo):
            combo.clear()
            combo.addItems(model_ids)
            combo.setCurrentIndex(combo.findText(current_text))
            combo.setEditText(current_text)

    def _set_refreshing(self, refreshing: bool):
        self.refresh_button.setEnabled(not refreshing)
        self.refresh_button.setText('Loading…' if refreshing else 'Refresh')

    def _show_status(self, message: str):
        button = self.refresh_button
        button.setToolTip(message)
        if button.isVisible():
            QToolTip.showText(button.mapToGlobal(button.rect().bottomLeft()), message, button)

    def _refresh(self):
        from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest

        try:
            catalog_url = first_model_catalog_url(self._endpoint_edit.currentText())
        except ValueError:
            catalog_url = None
        url = QUrl(catalog_url or '')
        if url.isEmpty() or not url.isValid():
            self._show_status('Enter a valid HTTP or HTTPS endpoint to load models.')
            return
        if self._network is None:
            self._network = QNetworkAccessManager(self)
            self._network.finished.connect(self._catalog_finished)
        request = QNetworkRequest(url)
        request.setTransferTimeout(10_000)
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.SameOriginRedirectPolicy,
        )
        api_key = self._api_key_edit.text().strip()
        if api_key:
            request.setRawHeader(b'Authorization', b'Bearer ' + api_key.encode('utf-8'))
        self._set_refreshing(True)
        self._reply = self._network.get(request)

    def _catalog_finished(self, reply):
        from PySide6.QtNetwork import QNetworkReply, QNetworkRequest

        reply.deleteLater()
        if reply is not self._reply:
            return
        self._reply = None
        self._set_refreshing(False)
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        if isinstance(status, int) and status >= 400:
            self._show_status(f'The model list request returned HTTP {status}. You can enter a model ID manually.')
            return
        if reply.error() != QNetworkReply.NetworkError.NoError:
            self._show_status('Could not load the model list. Check the endpoint or enter a model ID manually.')
            return
        try:
            response = json.loads(bytes(reply.readAll()))
        except ValueError:
            response = None
        entries = response.get('data') if isinstance(response, dict) else None
        if not isinstance(entries, list):
            self._show_status('This endpoint did not return a model list. You can enter a model ID manually.')
            return
        model_ids = sorted({
            entry['id'] for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get('id'), str) and entry['id'].strip()
        }, key=lambda model_id: (model_id.casefold(), model_id))
        self._set_models(model_ids)
        if model_ids:
            self._show_status(f'Found {len(model_ids)} models. Open the list to choose one.')
        else:
            self._show_status('The server returned no models. You can enter a model ID manually.')
