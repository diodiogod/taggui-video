"""Route Ctrl+wheel to the panel or the zoomable content under the pointer."""

from functools import partial

from PySide6.QtCore import QEvent, QObject, Qt, Slot
from PySide6.QtWidgets import QApplication, QWidget

from skins.application import panel_for_widget, panel_zoom_scale


class PanelZoomController(QObject):
    def __init__(self, window, settings):
        super().__init__(window)
        self._window = window
        self._settings = settings
        self._panels = {}
        self._content = {}
        self._reset_content = []
        self._text_views = {}

        image_tags = window.image_tags_editor
        self._register_text_views(image_tags, image_tags.image_tags_list, image_tags.ideogram_caption_list)
        self._register_text_views(image_tags, image_tags.descriptive_text_edit, image_tags.ideogram_json_text_edit)
        self._register_text_views(window.all_tags_editor, window.all_tags_editor.all_tags_list)

        pipeline_steps = window.pipeline_editor.step_list
        self._content[pipeline_steps] = pipeline_steps.adjust_card_zoom
        self._reset_content.append(pipeline_steps.set_card_zoom)
        for panel in (window.ideogram_caption_editor, window.auto_markings,
                      window.pipeline_editor, window.quick_sort_panel):
            self._panels[panel] = (panel.adjust_ui_zoom, panel.set_ui_zoom)
        for panel in (image_tags, window.all_tags_editor, window.auto_captioner,
                      window.folder_tree_panel, window.quick_tag_panel):
            self._register_scaled_panel(panel)
        self.register_browser(window.image_list)
        QApplication.instance().installEventFilter(self)

    def _register_text_views(self, panel, *views):
        self._text_views.setdefault(panel, []).extend(views)
        for view in views:
            self._content[view] = partial(self._step_text, view, views)
            self._reset_content.append(view.set_text_zoom)

    @staticmethod
    def _step_text(view, views, delta):
        percent = view.current_zoom + (view.zoom_step if delta > 0 else -view.zoom_step)
        for editor in views:
            editor.set_text_zoom(percent)

    def register_browser(self, browser):
        # Thumbnail zoom belongs to the gallery rather than the browser UI.
        self._content[browser.list_view] = None
        self._register_scaled_panel(browser)

    def _register_scaled_panel(self, panel):
        key = f'{panel.objectName()}_ui_zoom'
        set_zoom = partial(self._apply_zoom, panel, key)
        self._panels[panel] = (partial(self._step_panel, panel, set_zoom), set_zoom)
        set_zoom(self._settings.value(key, 100, type=int), persist=False)

    @staticmethod
    def _step_panel(panel, set_zoom, delta):
        percent = round(panel_zoom_scale(panel) * 100)
        set_zoom(percent + (10 if delta > 0 else -10))

    def _apply_zoom(self, panel, key, percent, *, persist=True):
        percent = max(60, min(160, percent))
        scale = percent / 100
        if scale == panel_zoom_scale(panel):
            return
        panel._panel_zoom_scale = scale
        self._window.application_skin.refresh_subtree(panel)
        for view in self._text_views.get(panel, ()):
            view.refresh_text_zoom()
        if persist:
            self._settings.setValue(key, percent)

    def eventFilter(self, watched, event):
        if (event.type() != QEvent.Type.Wheel or
                event.modifiers() != Qt.KeyboardModifier.ControlModifier or
                not isinstance(watched, QWidget)):
            return False
        panel = panel_for_widget(watched)
        if panel not in self._panels:
            return False
        action, _ = self._panels[panel]
        while watched is not panel:
            if watched in self._content:
                action = self._content[watched]
                break
            watched = watched.parentWidget()
        if action is None:
            return False
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if delta:
            action(delta)
        event.accept()
        return True

    @Slot()
    def reset(self):
        for _, set_zoom in self._panels.values():
            set_zoom(100)
        for set_zoom in self._reset_content:
            set_zoom(100)
        if self._window._secondary_browser is None:
            self._settings.setValue('secondary_image_list_ui_zoom', 100)
