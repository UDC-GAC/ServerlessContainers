#!/usr/bin/python
# -*- coding: utf-8 -*-
#
# Copyright (c) 2022 Universidade da Coruña
# Authors:
#     - Jonatan Enes [main](jonatan.enes@udc.es)
#     - Roberto R. Expósito
#     - Juan Touriño
#
# This file is part of the ServerlessContainers framework, from
# now on referred to as ServerlessContainers.
#
# ServerlessContainers is free software: you can redistribute it
# and/or modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation, either version 3
# of the License, or (at your option) any later version.
#
# ServerlessContainers is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with ServerlessContainers. If not, see <http://www.gnu.org/licenses/>.

import requests
from flask import Blueprint
from flask import abort
from flask import jsonify
from flask import request
from datetime import datetime, timezone
from functools import wraps
from threading import Lock
import time
from copy import deepcopy

import src.MyUtils.MyUtils as utils
import src.Scaler.LendingUtils as lending
from src.Orchestrator.utils import get_db, notify_energy_manager, energy_manager_scales, BACK_OFF_TIME_MS, MAX_TRIES, get_keys_from_requested_structure, get_resource_keys_from_requested_structure, check_resources_data_is_present, retrieve_structure
from src.Scaler.Scaler import CONFIG_DEFAULT_VALUES as SCALER_CONFIG_DEFAULTS
from src.Guardian.Guardian import Guardian # to use the following static methods: get_margin_from_boundary, get_amount_from_fit_to_usage, adjust_amount

structure_routes = Blueprint('structures', __name__)

CONTAINER_KEYS = ["name", "host_rescaler_ip", "host_rescaler_port", "host", "guard", "subtype"]
HOST_KEYS = ["name", "host", "subtype", "host_rescaler_ip", "host_rescaler_port"]
APP_KEYS = ["name", "guard", "subtype", "resources", "install_script", "install_files", "runtime_files", "output_dir", "start_script", "stop_script"]
STRUCTURE_STATES = ["running", "stopped", "hdfs_downloading", "hdfs_uploading"] ## They are currently used only for apps

# Requests that change host resources (subscribing or removing containers) pause the scaling services: they run one
# at a time, so a request does not reactivate a service while another one is still changing a host
# TODO: Apply this for scaler, only tested with EnergyManager currently
HOST_CHANGES_LOCK = Lock()
ENERGY_MANAGER_IDLE_TIMEOUT = 30


def print_with_date(msg):
    print("[{0}] {1}".format(datetime.now(tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S%z'), msg), flush=True)


def one_at_a_time(route):
    @wraps(route)
    def wrapper(*args, **kwargs):
        if not energy_manager_scales():
            return route(*args, **kwargs)
        with HOST_CHANGES_LOCK:
            return route(*args, **kwargs)
    return wrapper


@structure_routes.route("/structure/", methods=['GET'])
def get_structures():
    return jsonify(get_db().get_structures())


@structure_routes.route("/structure/<structure_name>", methods=['GET'])
def get_structure(structure_name):
    return jsonify(retrieve_structure(structure_name))


@structure_routes.route("/structure/<structure_name>/resources", methods=['GET'])
def get_structure_resources(structure_name):
    return jsonify(retrieve_structure(structure_name)["resources"])


@structure_routes.route("/structure/<structure_name>/resources/<resource>", methods=['GET'])
def get_structure_resource(structure_name, resource):
    try:
        return jsonify(retrieve_structure(structure_name)["resources"][resource])
    except KeyError:
        return abort(404)


@structure_routes.route("/structure/<structure_name>/resources/<resource>/<parameter>", methods=['GET'])
def get_structure_parameter_of_resource(structure_name, resource, parameter):
    try:
        return jsonify(retrieve_structure(structure_name)["resources"][resource][parameter])
    except KeyError:
        return abort(404)


@structure_routes.route("/structure/<structure_name>/resources/<resource>/<parameter>", methods=['PUT'])
def set_structure_parameter_of_resource(structure_name, resource, parameter):
    if not utils.valid_resource(resource):
        return abort(400, {"message": "Resource '{0}' is not valid".format(resource)})

    # Energy is a special case where 'current' value may be modified in order to experiment with dynamic power_budgets
    valid_parameters = ["max", "min", "weight"] + (["current"] if resource == "energy" else [])

    if parameter not in valid_parameters:
        return abort(400, {"message": "Invalid parameter state"})

    try:
        if parameter == "weight": value = float(request.json["value"])
        else: value = int(request.json["value"])
        if value < 0:
            return abort(400)
    except KeyError:
        return abort(400)

    structure = retrieve_structure(structure_name)
    if structure.get("resources", {}).get(resource, {}).get(parameter, -1) == value:
        return jsonify(201)

    # If 'current' parameter is being changed, first check is valid
    if parameter == "current":
        _min = structure.get("resources", {}).get(resource, {}).get("min", -1)
        _max = structure.get("resources", {}).get(resource, {}).get("max", -1)
        if not _min <= value <= _max:
            return abort(400, {"message": "Invalid value for 'current' parameter ({0}), it must be "
                                          "between 'min' ({1}) and 'max' ({2})".format(value, _min, _max)})

    put_done = False
    tries = 0
    changes = {"resources": {resource: {parameter: value}}}
    while not put_done:
        tries += 1
        structure["resources"][resource][parameter] = value
        get_db().partial_update_structure(structure, changes)

        time.sleep(BACK_OFF_TIME_MS / 1000)

        structure = retrieve_structure(structure_name)
        put_done = structure["resources"][resource][parameter] == value

        if tries >= MAX_TRIES:
            return abort(400, {"message": "MAX_TRIES updating database document"})
    notify_energy_manager()
    return jsonify(201)


def set_structure_parameter(structure_name, parameter, value):
    structure = retrieve_structure(structure_name)

    if parameter in structure and structure[parameter] == value:
        return jsonify(201)

    put_done = False
    tries = 0
    changes = {parameter: value}
    while not put_done:
        tries += 1
        structure[parameter] = value
        get_db().partial_update_structure(structure, changes)

        time.sleep(BACK_OFF_TIME_MS / 1000)

        structure = retrieve_structure(structure_name)
        put_done = structure[parameter] == value

        if tries >= MAX_TRIES:
            return abort(400, {"message": "MAX_TRIES updating database document"})
    return jsonify(201)


def set_structure_boolean_parameter(structure_name, parameter, state):
    if state not in [True, False]:
        return abort(400, {"message": "Invalid {0} state".format(parameter)})

    return set_structure_parameter(structure_name, parameter, state)


@structure_routes.route("/structure/<structure_name>/state/<structure_state>", methods=['PUT'])
def set_structure_state(structure_name, structure_state):
    structure_state = structure_state.lower()
    if structure_state not in STRUCTURE_STATES:
        return abort(400, {"message": f"Invalid {structure_state} state for structure {structure_name}; only {STRUCTURE_STATES} are allowed"})

    return set_structure_parameter(structure_name, "state", structure_state)


@structure_routes.route("/structure/<structure_name>/app_started", methods=['PUT'])
def set_container_app_started(structure_name):
    if retrieve_structure(structure_name)["subtype"] != "container":
        return abort(400, {"message": "Structure {0} is not a container".format(structure_name)})
    if not energy_manager_scales():
        return jsonify(201)
    # Notify EnergyManager (it does not scale containers until they are started)
    response = set_structure_parameter(structure_name, "app_started", time.time())
    notify_energy_manager()
    return response


@structure_routes.route("/structure/<structure_name>/guard", methods=['PUT'])
def set_structure_to_guarded(structure_name):
    return set_structure_boolean_parameter(structure_name, "guard", True)


@structure_routes.route("/structure/<structure_name>/unguard", methods=['PUT'])
def set_structure_to_unguarded(structure_name):
    return set_structure_boolean_parameter(structure_name, "guard", False)


@structure_routes.route("/structure/<structure_name>/resources/<resource>/guard", methods=['PUT'])
def set_structure_resource_to_guarded(structure_name, resource):
    return set_structure_multiple_resources_to_guard_state(structure_name, [resource], True)


@structure_routes.route("/structure/<structure_name>/resources/<resource>/unguard", methods=['PUT'])
def set_structure_resource_to_unguarded(structure_name, resource):
    return set_structure_multiple_resources_to_guard_state(structure_name, [resource], False)


def set_structure_multiple_resources_to_guard_state(structure_name, resources, state):
    structure = retrieve_structure(structure_name)
    if "resources" not in structure:
        return abort(400, {"message": "Structure '{0}' has no resources to configure".format(structure_name)})
    else:
        for resource in resources:
            if not utils.valid_resource(resource):
                return abort(400, {"message": "Resource '{0}' is not valid".format(resource)})
            if resource not in structure["resources"]:
                return abort(400, {"message": "Resource '{0}' is missing in structure {1}".format(resource, structure_name)})

    # 1st check, in case nothing has to be done really
    put_done = True
    structure = retrieve_structure(structure_name)
    changes = {"resources": {}}
    for resource in resources:
        put_done = put_done and structure["resources"][resource]["guard"] == state
        changes["resources"][resource] = {"guard": state}

    tries = 0
    while not put_done:
        tries += 1
        for resource in resources:
            structure["resources"][resource]["guard"] = state

        get_db().partial_update_structure(structure, changes)

        time.sleep(BACK_OFF_TIME_MS / 1000)

        structure = retrieve_structure(structure_name)

        put_done = True
        for resource in resources:
            put_done = put_done and structure["resources"][resource]["guard"] == state

        if tries >= MAX_TRIES:
            return abort(400, {"message": "MAX_TRIES updating database document"})

    return jsonify(201)


def get_resources_to_change_guard_from_request(request):
    resources = None
    data = request.json
    if not data:
        abort(400, {"message": "empty content"})
    try:
        resources = data["resources"]
        if not isinstance(resources, (list, str)):
            abort(400, {"message": "invalid content, resources must be a list or a string"})
    except (KeyError, TypeError):
        abort(400, {"message": "invalid content, must be a json object with resources as key"})
    return resources


@structure_routes.route("/structure/<structure_name>/resources/guard", methods=['PUT'])
def set_structure_multiple_resources_to_guarded(structure_name):
    resources = get_resources_to_change_guard_from_request(request)
    return set_structure_multiple_resources_to_guard_state(structure_name, resources, True)


@structure_routes.route("/structure/<structure_name>/resources/unguard", methods=['PUT'])
def set_structure_multiple_resources_to_unguarded(structure_name):
    resources = get_resources_to_change_guard_from_request(request)
    return set_structure_multiple_resources_to_guard_state(structure_name, resources, False)


@structure_routes.route("/structure/<structure_name>/limits", methods=['GET'])
def get_structure_limits(structure_name):
    try:
        return jsonify(get_db().get_limits(retrieve_structure(structure_name))["resources"])
    except ValueError:
        return abort(404)


@structure_routes.route("/structure/<structure_name>/limits/<resource>", methods=['GET'])
def get_structure_resource_limits(structure_name, resource):
    try:
        return jsonify(get_db().get_limits(retrieve_structure(structure_name))["resources"][resource])
    except ValueError:
        return abort(404)


@structure_routes.route("/structure/<structure_name>/limits/<resource>/boundary", methods=['PUT'])
def set_structure_resource_limit_boundary(structure_name, resource):
    if not utils.valid_resource(resource):
        return abort(400, {"message": "Resource '{0}' is not valid".format(resource)})

    try:
        value = int(request.json["value"])
        if value < 0 or value > 100:
            return abort(400)
    except ValueError:
        return abort(500)

    structure = retrieve_structure(structure_name)
    structure_limits = get_db().get_limits(structure)

    current_boundary = structure_limits.get("resources", {}).get(resource, {}).get("boundary", -1)
    changes = {"resources": {resource: {"boundary": value}}}

    if current_boundary == value:
        pass
    else:
        put_done = False
        tries = 0
        while not put_done:
            tries += 1
            structure_limits["resources"][resource]["boundary"] = value
            get_db().partial_update_limit(structure_limits, changes)

            time.sleep(BACK_OFF_TIME_MS / 1000)

            structure = retrieve_structure(structure_name)
            structure_limits = get_db().get_limits(structure)

            put_done = structure_limits["resources"][resource]["boundary"] == value

            if tries >= MAX_TRIES:
                return abort(400, {"message": "MAX_TRIES updating database document"})

    notify_energy_manager()
    return jsonify(201)


# TODO: Merge with set_structure_resource_limit_boundary
@structure_routes.route("/structure/<structure_name>/limits/<resource>/boundary_type", methods=['PUT'])
def set_structure_resource_limit_boundary_type(structure_name, resource):
    if not utils.valid_resource(resource):
        return abort(400, {"message": "Resource '{0}' is not valid".format(resource)})

    try:
        value = str(request.json["value"])
        if value not in ["percentage_of_max", "percentage_of_current"]:
            return abort(400)
    except ValueError:
        return abort(500)

    structure = retrieve_structure(structure_name)
    structure_limits = get_db().get_limits(structure)

    current_boundary_type = structure_limits.get("resources", {}).get(resource, {}).get("boundary_type", "")
    changes = {"resources": {resource: {"boundary_type": value}}}
    if current_boundary_type == value:
        pass
    else:
        put_done = False
        tries = 0
        while not put_done:
            tries += 1
            structure_limits["resources"][resource]["boundary_type"] = value
            get_db().partial_update_limit(structure_limits, changes)

            time.sleep(BACK_OFF_TIME_MS / 1000)

            structure = retrieve_structure(structure_name)
            structure_limits = get_db().get_limits(structure)

            put_done = structure_limits["resources"][resource]["boundary_type"] == value

            if tries >= MAX_TRIES:
                return abort(400, {"message": "MAX_TRIES updating database document"})

    notify_energy_manager()
    return jsonify(201)


def disable_service(service):
    service["config"]["ACTIVE"] = False
    get_db().partial_update_service(service, {"config": {"ACTIVE": False}})


def restore_service_state(service, previous_state):
    service["config"]["ACTIVE"] = previous_state
    get_db().partial_update_service(service, {"config": {"ACTIVE": previous_state}})

def wait_energy_manager_idle():
    # Two new heartbeats ensure that any iteration that read ACTIVE=True has completed and persisted its changes to CouchDB
    def heartbeat():
        beat = get_db().get_service("energy_manager").get("heartbeat", 0)
        return beat if isinstance(beat, (int, float)) else 0

    last, new_beats, start = heartbeat(), 0, time.time()
    if start - last > ENERGY_MANAGER_IDLE_TIMEOUT:
        return True
    while new_beats < 2:
        if time.time() - start > ENERGY_MANAGER_IDLE_TIMEOUT:
            return False
        time.sleep(0.1)
        beat = heartbeat()
        if beat != last:
            last, new_beats = beat, new_beats + 1
    return True


@structure_routes.route("/structure/container/<structure_name>/<app_name>", methods=['PUT'])
def subscribe_container_to_app(structure_name, app_name):
    container = retrieve_structure(structure_name)
    app = retrieve_structure(app_name)
    cont_name = container["name"]

    # Look for any application that hosts this container, to make sure it is not already subscribed
    apps = get_db().get_structures(subtype="application")
    for application in apps:
        if cont_name in application["containers"]:
            return abort(400, {"message": "Container '{0}' is already subscribed to app '{1}'".format(cont_name, application["name"])})

    app["containers"].append(cont_name)
    get_db().partial_update_structure(app, {"containers": app["containers"]})
    notify_energy_manager()

    return jsonify(201)


@structure_routes.route("/structure/container/<structure_name>/<app_name>", methods=['DELETE'])
def desubscribe_container_from_app(structure_name, app_name):
    container = retrieve_structure(structure_name)
    app = retrieve_structure(app_name)

    cont_name = container["name"]
    if cont_name not in app["containers"]:
        return abort(400, {"message": "Container '{0}' missing in app '{1}'".format(cont_name, app_name)})
    else:
        app["containers"].remove(cont_name)
        get_db().partial_update_structure(app, {"containers": app["containers"]})
        notify_energy_manager()

    return jsonify(201)


def free_container_cores(cont_name, host):
    changes = {"core_usage_mapping": {}, "free": {}}
    core_map = host["resources"]["cpu"]["core_usage_mapping"]
    freed_shares = 0
    for core in core_map:
        if cont_name in core_map[core]:
            core_shares = core_map[core][cont_name]
            freed_shares += core_shares
            core_map[core][cont_name] = 0
            core_map[core]["free"] += core_shares
            changes["core_usage_mapping"][core] = {cont_name: -core_shares, "free": core_shares}

    host["resources"]["cpu"]["core_usage_mapping"] = core_map
    host["resources"]["cpu"]["free"] += freed_shares
    if freed_shares == 0:
        return {}

    changes["free"] = freed_shares

    return changes


def free_container_disks(container, container_phy_resources, host, not_freed=None):
    not_freed = not_freed or {}
    disk_name = container["resources"]["disk"]["name"]
    if "disks" not in host["resources"]:
        return abort(400, {"message": "Host does not have disks"})
    else:
        try:
            if "disk_read" not in container_phy_resources or "disk_write" not in container_phy_resources:
                return abort(400, {"message": "Missing disk read or write bandwidth in container {0}".format(container)})

            #current_disk_read_bw = container["resources"]["disk_read"]["current"]
            #current_disk_write_bw = container["resources"]["disk_write"]["current"]

            # Borrowed bandwidth and lent bandwidth now owned by other containers are not returned to 'free'
            current_disk_read_bw = int(container_phy_resources["disk_read"]["disk_read_limit"]) - not_freed.get("disk_read", 0)
            current_disk_write_bw = int(container_phy_resources["disk_write"]["disk_write_limit"]) - not_freed.get("disk_write", 0)

            host["resources"]["disks"][disk_name]["free_read"] += current_disk_read_bw
            host["resources"]["disks"][disk_name]["free_write"] += current_disk_write_bw
            host["resources"]["disks"][disk_name]["load"] -= 1

            return {disk_name: {"free_read": current_disk_read_bw, "free_write": current_disk_write_bw, "load": -1}}
        except KeyError:
            return abort(400, {"message": "Host does not have requested disk {0}".format(disk_name)})


def settle_container_lending(container, host):
    """Settle the resources lent and borrowed by a container before unsubscribing it, returning, for each resource,
    the amount of its allocation that must not be returned to the host 'free' pool"""
    not_freed = {}
    bound_disk = container["resources"].get("disk", {}).get("name")
    for resource in lending.LENDABLE_RESOURCES:
        if resource not in container["resources"]:
            continue
        try:
            not_freed[resource] = lending.settle_unsubscribed_container(host, resource, container["name"], bound_disk)
        except KeyError:
            # Host has no info for this resource (e.g., container has no bound disk)
            continue
    return not_freed

def free_container_resources(container, container_phy_resources, host, not_freed=None):
    not_freed = not_freed or {}
    cont_name = container["name"]
    changes = {"resources": {}}
    for resource in container["resources"]:
        if resource == 'cpu':
            cpu_changes = free_container_cores(cont_name, host)
            if cpu_changes:
                changes["resources"]["cpu"] = cpu_changes
        elif resource in ['disk_read', 'disk_write']:
            continue
        elif resource == 'disk':
            disk_changes = free_container_disks(container, container_phy_resources, host, not_freed)
            if disk_changes:
                changes["resources"]["disks"] = disk_changes
        else:
            # Borrowed resources and lent resources now owned by other containers are not returned to 'free'
            freed_amount = int(container_phy_resources[resource]["{0}_limit".format(resource)]) - not_freed.get(resource, 0)
            host["resources"][resource]["free"] += freed_amount
            changes["resources"][resource] = {"free": freed_amount}
    return changes


@structure_routes.route("/structure/container/<structure_name>", methods=['DELETE'])
@one_at_a_time
def desubscribe_container(structure_name):
    # Disable the scaling service to ensure container limits are not modified, also involving host modifications
    # Example:
    # 1 -> Orchestrator reads container memory limit is 1024 MB
    # 2 -> Scaler reduces container memory by 512 MB and increases host free memory by 512 MB
    # 3 -> Orchestrator removes and container and increases host free memory by 1024 MB (it should be increased by 512 MB only)
    # To avoid this, Scaler is disabled and Orchestrator waits scaler_polling_freq to ensure current iteration is finished

    # Disable the scaling service (Scaler or EnergyManager)
    energy_manager_enabled = energy_manager_scales()
    scaling_service = get_db().get_service("energy_manager") if energy_manager_enabled else get_db().get_service("scaler")
    previous_state = scaling_service["config"].get("ACTIVE", False if energy_manager_enabled else SCALER_CONFIG_DEFAULTS["ACTIVE"])
    if previous_state:
        disable_service(scaling_service)
        if energy_manager_enabled and not wait_energy_manager_idle():
            print_with_date("Warning, the EnergyManager did not finish its iteration in {0} seconds".format(ENERGY_MANAGER_IDLE_TIMEOUT))

    disabled_start = time.time()

    # Look for any application that hosts this container, and remove it from the list
    apps = get_db().get_structures(subtype="application")
    for app in apps:
        if structure_name in app["containers"]:
            desubscribe_container_from_app(structure_name, app["name"])

    # Container info can be read while Scaler has not finished, because resource info is now got from NodeRescaler
    container = retrieve_structure(structure_name)
    container["resources"].keys()
    node_scaler_session = requests.Session()

    # Wait until Scaler have finished current iteration (the EnergyManager has already been waited for through heartbeats)
    if not energy_manager_enabled and previous_state:
        polling_freq = scaling_service["config"].get("POLLING_FREQUENCY", SCALER_CONFIG_DEFAULTS["POLLING_FREQUENCY"])
        already_disabled = disabled_start - time.time()
        time.sleep(max(int(polling_freq - already_disabled), 0))

    try:
        # Get container real limits
        container_phy_resources = utils.get_single_container_info_from_rescaler(container["host_rescaler_ip"],
                                                                                container["host_rescaler_port"],
                                                                                structure_name,
                                                                                container["resources"].keys(),
                                                                                node_scaler_session, True)
        if container_phy_resources is not None:
            # Get host
            host = get_db().get_structure(container["host"])
            original_host = deepcopy(host)

            # Settle resources lent and borrowed by the container before freeing the rest of its resources
            not_freed = settle_container_lending(container, host)
            free_container_resources(container, container_phy_resources, host, not_freed)

            # Persist host changes as differences, as other services may be updating the host concurrently
            changes = utils.compute_differences(original_host, host)
            get_db().safe_update_structure(host["_id"], changes)
        else:
            ## Show error but continue anyways
            print_with_date("Warning, resources for container {0} were not found, it was probably already deleted".format(structure_name))

    except Exception as e:
        restore_service_state(scaling_service, previous_state)
        return abort(400, {"message": "Error updating host {0}: {1}".format(container["host"], str(e))})

    # Delete the document for this container
    try:
        get_db().delete_structure(container)
    except Exception as e:
        print_with_date("Unexpected error removing container {0} from StateDatabase".format(structure_name, str(e)))

    # Delete the limits for this container
    try:
        limits = get_db().get_limits(container)
        get_db().delete_limit(limits)
    except ValueError:
        print_with_date("Container {0} has no limits, ignoring limits delete".format(structure_name))

    # Restore the previous state of the Scaler service
    restore_service_state(scaling_service, previous_state)
    if energy_manager_enabled:
        notify_energy_manager()

    return jsonify(201)


def map_container_to_host_cores(cont_name, host, needed_shares, core_distribution):
    def _add_core(_core, _shares):
        # Save changed amount in core usage mapping
        if _core not in cpu_changes["core_usage_mapping"]:
            cpu_changes["core_usage_mapping"][_core] = {"free": 0, cont_name: 0}
        cpu_changes["core_usage_mapping"][_core]["free"] -= _shares
        cpu_changes["core_usage_mapping"][_core][cont_name] += _shares

        # Update host local copy
        core_map[_core]["free"] -= _shares
        if cont_name not in core_map[_core]:
            core_map[_core][cont_name] = 0
        core_map[_core][cont_name] += _shares

        if _core not in used_cores:
            used_cores.append(_core)

    core_map = host["resources"]["cpu"]["core_usage_mapping"]
    host_max_cores = int(host["resources"]["cpu"]["max"] / 100)
    host_cpu_list = [str(i) for i in range(host_max_cores)]

    pending_shares = needed_shares
    used_cores = []
    cpu_changes = {"core_usage_mapping": {}, "free": 0}
    completely_free_cores = [c for c in core_distribution if core_map[c]["free"] == 100]

    # Try getting completely free cores first
    for core in completely_free_cores:
        if pending_shares <= 0:
            break
        alloc_shares = min(core_map[core]["free"], pending_shares)
        _add_core(core, alloc_shares)
        pending_shares -= alloc_shares

    # If not enough, use other cores, starting with the ones with the largest free shares to avoid too much spread
    if pending_shares > 0:
        less_used_cores = [c for c in core_distribution if core_map[c]["free"] > 0]
        less_used_cores.sort(key=lambda c: core_map[c]["free"], reverse=True)  # Sort by free shares
        for core in less_used_cores:
            if pending_shares <= 0:
                break
            alloc_shares = min(core_map[core]["free"], pending_shares)
            _add_core(core, alloc_shares)
            pending_shares -= alloc_shares

    if pending_shares > 0:
        return abort(400, {"message": "Container host does not have enough free CPU shares as requested"})

    host["resources"]["cpu"]["free"] -= needed_shares
    cpu_changes["free"] -= needed_shares

    return used_cores, cpu_changes

def get_needed_amount(container, resource, limits, host_free):

    needed_amount = container["resources"][resource]["current"]

    # If current is a positive amount, return it
    # Else try to fit the minimum limit + boundaries (or just the min otherwise)
    if needed_amount == -1:
        ## Try to initially allocate fitting to zero usage
        resource_margin = Guardian.get_margin_from_boundary(
            limits[resource]['boundary'], 
            limits[resource]['boundary_type'], 
            container['resources'][resource], 
            resource
        )
        amount = Guardian.get_amount_from_fit_to_usage(container['resources'][resource]['min'], resource_margin, 0)
        adjusted_amount = Guardian.adjust_amount(
            amount, 
            container['resources'][resource], 
            {
                'upper': container['resources'][resource]['min'] - resource_margin, 
                'lower': container['resources'][resource]['min'] - int(2*resource_margin)
            }
        )
        needed_amount = container['resources'][resource]['min'] + adjusted_amount
        if host_free < needed_amount:
            ## Try to allocate minimum then
            needed_amount = container['resources'][resource]['min']

    return needed_amount

def map_container_to_host_disks(resource_dict, container, host, limits):
    disk_name = container["resources"]["disk"]["name"]
    if "disks" not in host["resources"]:
        return abort(400, {"message": "Host does not have disks"})

    try:
        free_disk_read_bw = host["resources"]["disks"][disk_name]["free_read"]
        free_disk_write_bw = host["resources"]["disks"][disk_name]["free_write"]
    except KeyError:
        return abort(400, {"message": "Host does not have requested disk {0}".format(disk_name)})

    consumed_disk_read_bw = host["resources"]["disks"][disk_name]["max_read"] - free_disk_read_bw
    consumed_disk_write_bw = host["resources"]["disks"][disk_name]["max_write"] - free_disk_write_bw
    total_free = max(host["resources"]["disks"][disk_name]["max_read"], host["resources"]["disks"][disk_name]["max_write"]) - consumed_disk_read_bw - consumed_disk_write_bw

    needed_disk_read_bw = get_needed_amount(container, "disk_read", limits, free_disk_read_bw)
    needed_disk_write_bw = get_needed_amount(container, "disk_write", limits, free_disk_write_bw)
    adjusted_read = container["resources"]["disk_read"]["current"] == -1
    adjusted_write = container["resources"]["disk_write"]["current"] == -1

    # Re-adjust resources if the sum exceeds the total free
    if adjusted_read and needed_disk_read_bw + needed_disk_write_bw > total_free:
        needed_disk_read_bw = container["resources"]["disk_read"]["min"]
    if adjusted_write and needed_disk_read_bw + needed_disk_write_bw > total_free:
        needed_disk_write_bw = container["resources"]["disk_write"]["min"]

    if needed_disk_read_bw > free_disk_read_bw or needed_disk_write_bw > free_disk_write_bw or needed_disk_read_bw + needed_disk_write_bw > total_free:
        return abort(400, {"message": "Container host does not have enough free bandwidth requested on disk {0}".format(disk_name)})

    host["resources"]["disks"][disk_name]["free_read"] -= needed_disk_read_bw
    host["resources"]["disks"][disk_name]["free_write"] -= needed_disk_write_bw
    host["resources"]["disks"][disk_name]["load"] += 1

    disk_changes = {disk_name: {"free_read": -needed_disk_read_bw, "free_write": -needed_disk_write_bw, "load": 1}}

    return needed_disk_read_bw, needed_disk_write_bw, disk_changes

def map_container_to_host_resources(container, host, cpu_topology, limits):
    cont_name = container["name"]
    resource_dict = {}
    changes = {"resources": {}}
    for resource in container["resources"]:
        if resource in ['disk_read', 'disk_write']:
            continue
        resource_dict[resource] = {}
        if resource == 'disk':
            read_limit, write_limit, disk_changes = map_container_to_host_disks(resource_dict, container, host, limits)
            resource_dict["disk_read"] = {"disk_read_limit": read_limit}
            resource_dict["disk_write"] = {"disk_write_limit": write_limit}
            if disk_changes:
                changes["resources"]["disks"] = disk_changes
        else:
            needed_amount = get_needed_amount(container, resource, limits, host["resources"][resource]["free"])
            if host["resources"][resource]["free"] < needed_amount:
                return abort(400, {"message": "Host does not have enough free {0}".format(resource)})
            if resource == 'cpu':
                core_distribution = utils.generate_core_dist(cpu_topology, "Group_PP_LL")
                used_cores, cpu_changes = map_container_to_host_cores(cont_name, host, needed_amount, core_distribution)
                resource_dict[resource]["cpu_allowance_limit"] = needed_amount
                resource_dict[resource]["cpu_num"] = ",".join(used_cores)
                if cpu_changes:
                    changes["resources"]["cpu"] = cpu_changes
            else:
                host["resources"][resource]["free"] -= needed_amount
                changes["resources"][resource] = {"free": -needed_amount}
                resource_dict[resource]["{0}_limit".format(resource)] = needed_amount

    return resource_dict, changes


def check_name_mismatch(name1, name2):
    if name1 != name2:
        return abort(400, {"message": "Name mismatch {0} != {1}".format(name1, name2)})


def check_structure_exists(structure_name, structure_type, searching_for_existence):
    structure_exists = None
    try:
        structure = get_db().get_structure(structure_name)
        if structure:
            structure_exists = True
    except ValueError:
        structure_exists = False

    # If structure exists and we do not want it to exist
    if structure_exists and not searching_for_existence:
        return abort(400, {"message": "Structure {0} with name {1} already exists".format(structure_type, structure_name)})

    # If structure doesn't exist and we want it to exist
    if not structure_exists and searching_for_existence:
        return abort(400, {"message": "Structure {0} with name {1} does not exist".format(structure_type, structure_name)})


@structure_routes.route("/structure/container/<structure_name>", methods=['PUT'])
@one_at_a_time
def subscribe_container(structure_name):
    node_scaler_session = requests.Session()
    req_cont = request.json["container"]
    req_limits = request.json["limits"]

    # Check that all the needed container data is present on the request
    container = get_keys_from_requested_structure(req_cont, CONTAINER_KEYS)

    # Check that all the needed data for resources is present on the request
    check_resources_data_is_present(request.json, ["container", "limits"])

    # Check if the container already exists
    check_structure_exists(structure_name, "container", False)

    # Check that its supposed host exists and that it reports this container
    check_structure_exists(container["host"], "host", True)
    host_containers = utils.get_containers_info_from_rescaler(container["host_rescaler_ip"], container["host_rescaler_port"], [], node_scaler_session, True)
    if container["name"] not in host_containers:
        return abort(400, {"message": "Container host does not report any container named '{0}'".format(container["name"])})

    # Check that the endpoint requested container name matches with the one in the request
    check_name_mismatch(container["name"], structure_name)

    # Get data corresponding to container resources
    container["resources"] = {}
    mandatory_resource_keys = ["max", "min", "current", "guard"]
    optional_resource_keys = ["weight"]
    mandatory_keys = {
        "cpu": mandatory_resource_keys,
        "mem": mandatory_resource_keys,
        "energy": mandatory_resource_keys,
        "disk": ["name", "path"],
        "disk_read": mandatory_resource_keys,
        "disk_write": mandatory_resource_keys
    }
    optional_keys = {
        "cpu": optional_resource_keys,
        "mem": optional_resource_keys,
        "energy": optional_resource_keys,
        "disk": [],
        "disk_read": optional_resource_keys,
        "disk_write": optional_resource_keys
    }
    for resource in req_cont["resources"]:
        get_resource_keys_from_requested_structure(req_cont, container, resource, mandatory_keys[resource], optional_keys[resource])

    # Get data corresponding to container resource limits
    limits = {"resources": {}}
    for resource in req_limits["resources"]:
        get_resource_keys_from_requested_structure(req_limits, limits, resource, ["boundary", "boundary_type"])
    limits["type"] = 'limit'
    limits["name"] = container["name"]

    # Get the host info (the EnergyManager is paused: it keeps host core maps in memory and would not see these cores taken)
    energy_manager_enabled = energy_manager_scales()
    if energy_manager_enabled:
        scaling_service = get_db().get_service("energy_manager")
        previous_state = scaling_service["config"].get("ACTIVE", False)
        disable_service(scaling_service)
    try:
        if energy_manager_enabled and previous_state and not wait_energy_manager_idle():
            print_with_date("Warning, the EnergyManager did not finish its iteration in {0} seconds".format(ENERGY_MANAGER_IDLE_TIMEOUT))
        host = get_db().get_structure(container["host"])
        cpu_topology = utils.get_cpu_topology(node_scaler_session, container)
        resource_dict, changes = map_container_to_host_resources(container, host, cpu_topology, limits['resources'])

        # Set container physical resources through NodeRescaler
        utils.set_container_physical_resources(node_scaler_session, container, resource_dict, True)
        get_db().add_structure(container)
        get_db().safe_update_structure(host["_id"], changes)

        # Check if limits already exist
        try:
            existing_limit = get_db().get_limits(container)
            existing_limit['resources'] = limits['resources']
            get_db().partial_update_limit(existing_limit, {"resources": limits['resources']})
        except ValueError:
            # Limits do not exist yet
            get_db().add_limit(limits)

    except Exception as e:
        print_with_date("Unexpected error during {0} subscription, aborting operation: {1}".format(structure_name, str(e)))
        return abort(400, {"message": "Error updating host {0}: {1}".format(container["host"], str(e))})
    finally:
        if energy_manager_enabled:
            restore_service_state(scaling_service, previous_state)

    if energy_manager_enabled:
        notify_energy_manager()
    return jsonify(201)


@structure_routes.route("/structure/host/<structure_name>", methods=['PUT'])
def subscribe_host(structure_name):
    req_host = request.json
    node_scaler_session = requests.Session()

    # Check that all the needed data is present on the request
    host = get_keys_from_requested_structure(req_host, HOST_KEYS)

    # Check host name in payload and host name in URL are the same
    check_name_mismatch(host["name"], structure_name)

    # Check if the host already exists in StateDatabase
    check_structure_exists(structure_name, "host", False)

    # Check that this supposed host exists and has its node scaler up
    try:
        host_containers = utils.get_containers_info_from_rescaler(host["host_rescaler_ip"], host["host_rescaler_port"], [], node_scaler_session, True)
        if host_containers is None:
            raise RuntimeError()
    except Exception:
        return abort(400, {"message": "Could not connect to this host, is it up and has its node scaler up?"})

    # Check that all the needed data for resources is present on the request
    check_resources_data_is_present({"host": req_host}, ["host"])

    # Get data corresponding to host resources
    host["resources"] = {}
    for resource in req_host["resources"]:
        if resource == 'disks':
            host["resources"][resource] = {}
            for disk in req_host["resources"][resource]:
                new_disk = {}
                for key in ["type", "load", "path", "max_read", "free_read", "max_write", "free_write"]:
                    if key not in disk:
                        return abort(400, {"message": "Missing key '{0}' in disk resource information".format(key)})
                    else:
                        new_disk[key] = disk[key]
                host["resources"][resource][disk["name"]] = new_disk
        else:
            get_resource_keys_from_requested_structure(req_host, host, resource, ["max", "free"])

    # Set all host cores free
    host["resources"]["cpu"]["core_usage_mapping"] = {}
    for n in range(0, int(int(host["resources"]["cpu"]["max"]) / 100)):
        host["resources"]["cpu"]["core_usage_mapping"][str(n)] = {"free": 100}

    # Host looks good, insert it into the database
    get_db().add_structure(host)

    return jsonify(201)


@structure_routes.route("/structure/host/<structure_name>", methods=['DELETE'])
def desubscribe_host(structure_name):
    host = retrieve_structure(structure_name)

    # Delete the document for this structure
    get_db().delete_structure(host)

    return jsonify(201)


@structure_routes.route("/structure/apps/<structure_name>", methods=['PUT'])
def subscribe_app(structure_name):
    req_app = request.json["app"]
    req_limits = request.json["limits"]

    # Check that all the needed data is present on the request
    app = get_keys_from_requested_structure(req_app, APP_KEYS, ["framework"])

    # Check app name in payload and app name in URL are the same
    check_name_mismatch(app["name"], structure_name)

    # Check if the app already exists
    check_structure_exists(structure_name, "application", False)

    # Check that all the needed data for resources is present on the request
    check_resources_data_is_present(request.json, ["app", "limits"])

    # Get data corresponding to app resources
    app["resources"] = {}
    for resource in req_app["resources"]:
        get_resource_keys_from_requested_structure(req_app, app, resource, ["max", "min", "guard"], ["weight"])

    app["containers"] = []
    app["state"] = req_app.get("state", "stopped")

    # Check that all the needed data for resources is present on the requested container LIMITS
    limits = {"resources": {}}
    for resource in req_limits["resources"]:
        get_resource_keys_from_requested_structure(req_limits, limits, resource, ["boundary", "boundary_type"])
    limits["type"] = 'limit'
    limits["name"] = app["name"]

    # Add app to the StateDatabase
    get_db().add_structure(app)

    # Check if limits already exist
    try:
        existing_limit = get_db().get_limits(app)
        existing_limit['resources'] = limits['resources']
        get_db().partial_update_limit(existing_limit, {"resources": limits['resources']})
    except ValueError:
        # Limits do not exist yet
        get_db().add_limit(limits)

    return jsonify(201)


@structure_routes.route("/structure/apps/<structure_name>", methods=['DELETE'])
def desubscribe_app(structure_name):
    app = retrieve_structure(structure_name)

    # Delete the document for this structure
    get_db().delete_structure(app)

    # Delete the limits for this structure
    limits = get_db().get_limits(app)
    get_db().delete_limit(limits)

    return jsonify(201)


@structure_routes.route("/structure/host/<structure_name>/disks", methods=['PUT'])
def add_disks_to_host(structure_name):
    data = request.json

    try:
        host = retrieve_structure(structure_name)
    except ValueError:
        return abort(404, {"message": "Host '{0}' does not exist".format(structure_name)})

    if "resources" not in host:
        return abort(404, {"message": "Missing resource information from host '{0}'".format(host)})

    if "disks" not in host['resources']:
        ## Create disks dict
        host["resources"]["disks"] = {}

    if "resources" not in data or "disks" not in data['resources']:
        return abort(400, {"message": "Missing resource information on request"})

    # Check that all the needed data is present on the request
    changes = {"resources": {"disks": {}}}
    for disk in data['resources']['disks']:

        if "name" not in disk:
            return abort(400, {"message": "Missing name disk resource"})

        if disk['name'] in host['resources']['disks']: continue

        new_disk = {}
        for key in ["type", "load", "path", "max_read", "free_read", "max_write", "free_write"]:
            if key not in disk:
                return abort(400, {"message": "Missing key {0} for disk resource".format(key)})
            else:
                new_disk[key] = disk[key]

        host["resources"]["disks"][disk["name"]] = new_disk
        changes["resources"]["disks"][disk["name"]] = new_disk

    get_db().partial_update_structure(host, changes)

    return jsonify(201)

## Used when extending LV
@structure_routes.route("/structure/host/<structure_name>/disks", methods=['POST'])
def update_host_disks(structure_name):
    data = request.json

    try:
        host = retrieve_structure(structure_name)
    except ValueError:
        return abort(404, {"message": "Host '{0}' does not exist".format(structure_name)})

    if "resources" not in host or "disks" not in host['resources']:
        return abort(404, {"message": "Missing disk resource information from host '{0}'".format(host)})

    if "resources" not in data or "disks" not in data['resources']:
        return abort(400, {"message": "Missing resource information on request"})

    # Check that all the needed data is present on the request
    changes = {"resources": {"disks": {}}}
    for disk in data['resources']['disks']:

        if "name" not in disk:
            return abort(400, {"message": "Missing name disk resource"})

        if disk['name'] not in host['resources']['disks']:
            return abort(404, {"message": "Missing disk {0} in host {1}".format(disk, structure_name)})

        disk_info = host['resources']['disks'][disk['name']]
        changes["resources"]["disks"][disk['name']] = {}
        for max_key, free_key in [("max_read", "free_read"), ("max_write", "free_write")]:
            if max_key not in disk:
                return abort(400, {"message": "Missing key '{0}'".format(max_key)})

            busy_bw = disk_info[max_key] - disk_info[free_key]
            disk_info[max_key] = disk[max_key]
            changes["resources"]["disks"][disk['name']][max_key] = disk[max_key]

            ## Update free BW
            disk_info[free_key] = disk_info[max_key] - busy_bw
            changes["resources"]["disks"][disk['name']][free_key] = disk_info[max_key] - busy_bw

    get_db().partial_update_structure(host, changes)

    return jsonify(201)
