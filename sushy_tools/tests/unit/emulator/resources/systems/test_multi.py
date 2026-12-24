#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import inspect
from unittest import mock

from oslotest import base as test_base

from sushy_tools.emulator.resources.systems import base
from sushy_tools.emulator.resources.systems import multidriver
from sushy_tools import error


def make_driver(name, uuid):
    driver = mock.create_autospec(base.AbstractSystemsDriver, instance=True)
    driver.driver = '<%s>' % name
    driver.systems = [uuid]

    def lookup(identity):
        if identity == uuid:
            return uuid
        if identity == name:
            raise error.AliasAccessError(uuid)
        raise error.NotFound()

    driver.uuid.side_effect = lookup
    return driver


class MultiDriverTestCase(test_base.BaseTestCase):

    def setUp(self):
        super().setUp()
        self.one = make_driver('one', 'uuid1')
        self.two = make_driver('two', 'uuid2')
        self.logger = mock.MagicMock()
        self.driver = multidriver.MultiDriver.initialize(
            {}, self.logger, [self.one, self.two])()

    def test_systems(self):
        self.assertEqual(['uuid1', 'uuid2'], self.driver.systems)
        self.assertEqual('<one>, <two>', self.driver.driver)

    def test_systems_without_a_backend(self):
        type(self.two).systems = mock.PropertyMock(
            side_effect=error.FishyError('down'))
        self.assertEqual(['uuid1'], self.driver.systems)
        self.logger.error.assert_called_once()

    def test_systems_without_any_backend(self):
        for backend in (self.one, self.two):
            type(backend).systems = mock.PropertyMock(
                side_effect=error.FishyError('down'))
        self.assertRaises(error.FishyError, lambda: self.driver.systems)

    def test_delegation(self):
        self.driver.set_power_state('uuid2', 'On')
        self.two.set_power_state.assert_called_once_with('uuid2', 'On')
        self.one.set_power_state.assert_not_called()
        self.driver.set_boot_image('uuid1', 'Cd', boot_image='x',
                                   write_protected=False)
        self.one.set_boot_image.assert_called_once_with(
            'uuid1', 'Cd', boot_image='x', write_protected=False)

    def test_a_uuid_only_asks_until_found(self):
        self.two.uuid.side_effect = error.FishyError('down')
        self.driver.set_power_state('uuid1', 'On')
        self.two.uuid.assert_not_called()

    def test_not_found(self):
        self.assertRaises(error.NotFound, self.driver.uuid, 'nope')

    def test_backend_that_cannot_answer_is_not_a_not_found(self):
        self.one.uuid.side_effect = error.FishyError('down')
        exc = self.assertRaises(error.FishyError, self.driver.uuid, 'nope')
        self.assertNotIsInstance(exc, error.NotFound)
        self.driver.set_power_state('uuid2', 'On')
        self.two.set_power_state.assert_called_once_with('uuid2', 'On')

    def test_name(self):
        exc = self.assertRaises(error.AliasAccessError,
                                self.driver.uuid, 'two')
        self.assertEqual('uuid2', str(exc))

    def test_name_in_both(self):
        self.two.uuid.side_effect = error.AliasAccessError('uuid2')
        self.assertRaises(error.Conflict, self.driver.uuid, 'one')

    def test_calls_without_a_system(self):
        self.one.find_or_create_storage_volume.side_effect = (
            error.NotSupportedError())
        self.driver.find_or_create_storage_volume({})
        self.two.find_or_create_storage_volume.assert_called_once_with({})
        self.two.set_http_boot_uri.side_effect = error.NotSupportedError()
        self.one.set_http_boot_uri.side_effect = error.NotSupportedError()
        self.assertRaises(error.NotSupportedError,
                          self.driver.set_http_boot_uri, 'http://x')

    def test_every_method_is_delegated(self):
        for name, method in inspect.getmembers(base.AbstractSystemsDriver,
                                               inspect.isfunction):
            if name.startswith('_'):
                continue
            self.assertIsNot(method, getattr(multidriver.MultiDriver, name),
                             name)
