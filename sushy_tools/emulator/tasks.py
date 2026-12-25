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

import threading
import uuid

from sushy_tools import error

# Finished tasks to remember
KEEP = 100


class Tasks:
    """Work that goes on after the reply, shown as Redfish tasks

    The tasks are kept in memory: after a restart of the emulator, a client
    that asks for its task is told that it does not exist.
    """

    def __init__(self, logger):
        self._logger = logger
        self._lock = threading.Lock()
        self._tasks = {}

    def start(self, name, system, func):
        """Run a function in the background

        :param name: name of the task
        :param system: UUID of the system that the task works on
        :param func: function to call without arguments
        :returns: ID of the task
        :raises: Conflict if another task works on the system
        """
        task = {'id': str(uuid.uuid4()), 'name': name, 'system': system,
                'state': 'Running', 'message': ''}

        with self._lock:
            if any(other['system'] == system and other['state'] == 'Running'
                   for other in self._tasks.values()):
                raise error.Conflict(
                    'Another task is running for system %s' % system)
            finished = [key for key, other in self._tasks.items()
                        if other['state'] != 'Running']
            for key in finished[:max(0, len(finished) - KEEP + 1)]:
                del self._tasks[key]
            self._tasks[task['id']] = task

        threading.Thread(
            target=self._run, args=(task, func), daemon=True).start()
        return task['id']

    def _run(self, task, func):
        try:
            func()
        except Exception as exc:
            state, message = 'Exception', str(exc) or exc.__class__.__name__
            self._logger.error('%s of system %s failed: %s', task['name'],
                               task['system'], message,
                               exc_info=not isinstance(exc, error.FishyError))
        else:
            state, message = 'Completed', ''
            self._logger.info('%s of system %s is complete', task['name'],
                              task['system'])
        with self._lock:
            task.update(state=state, message=message)

    def get(self, identity):
        """Get a copy of a task

        :raises: NotFound if there is no such task
        """
        with self._lock:
            try:
                return dict(self._tasks[identity])
            except KeyError:
                raise error.NotFound('Task %s was not found' % identity)
