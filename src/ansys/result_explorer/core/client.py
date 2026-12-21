# Copyright (C) 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Result Explorer client for gRPC communication."""

import base64
import json
import ssl
import warnings
from collections.abc import Iterator
from functools import wraps
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

import grpc
from ansys.api.result_explorer.v0 import (
    app_pb2_grpc,
    filesystem_pb2_grpc,
    solution_pb2_grpc,
    workspace_pb2_grpc,
)

from ansys.result_explorer.core import models

from .exceptions import ResultExplorerError, UnsecureConnectionWarning
from .models import ConnectionToken, HpsData
from .objects import Solution, Viewport, Workspace

if TYPE_CHECKING:
    from .launch import ResultExplorerInstance, ResultExplorerWebSession

_READ_BYTES_SIZE: Final[int] = 512 * 1024  # 512 Kb
DEFAULT_RESULT_PROVIDER = "Local"
RX_SESSION_EXTENSION = ".rxs"


def _fetch_server_certificate(host: str, port: int, timeout: float = 10.0) -> bytes:
    """Download the certificate presented by a TLS server without verifying it.

    Parameters
    ----------
    host : str
        Hostname or IP address. IPv6 addresses may be enclosed in brackets.
    port : int
        Port number.
    timeout : float, optional
        Connection timeout in seconds. Default is 10.

    Returns
    -------
    bytes
        PEM-encoded server certificate.

    """
    # gRPC targets bracket IPv6 addresses; sockets need them bare
    hostname = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        pem = ssl.get_server_certificate((hostname, port), timeout=timeout)
    except OSError as e:
        raise ResultExplorerError(
            f"Unable to retrieve the server certificate from {host}:{port}: {e}"
        ) from e
    return pem.encode("utf-8")


class GrpcStubWrapper:
    """Wrapper that automatically handles gRPC errors and injects metadata for insecure channels."""

    def __init__(self, stub: object, metadata: list[tuple[str, str]] | None = None) -> None:
        """Initialize the gRPC stub wrapper.

        Parameters
        ----------
        stub
            The gRPC stub to wrap.
        metadata : list of (str, str) tuples, optional
            Metadata to inject into gRPC calls.

        """
        self._stub = stub
        self._metadata = metadata

    def __getattr__(self, name: str) -> object:
        """Get attribute from wrapped stub, wrapping callable methods."""
        attr = getattr(self._stub, name)

        # Only wrap callable methods (the actual gRPC service methods)
        if not callable(attr):
            return attr

        @wraps(attr)
        def wrapper(*args: object, **kwargs: object) -> object:
            # Inject metadata for insecure connections (for secure, it's in channel credentials)
            if self._metadata and "metadata" not in kwargs:
                kwargs["metadata"] = self._metadata
            try:
                return attr(*args, **kwargs)
            except grpc.RpcError as e:
                raise ResultExplorerError.from_grpc_error(e) from None

        return wrapper


class Client:
    """Client for communicating with Result Explorer.

    Provides gRPC-based access to Result Explorer services for managing
    solutions, workspaces, and result providers.
    """

    def __init__(
        self,
        session_id: str,
        host: str = "localhost",
        grpc_port: int = 50000,
        grpc_resource_name: str | None = None,
        ca_cert_path: str | Path | None = None,
        insecure: bool = False,
        custom_headers: list[tuple[str, str]] | None = None,
        instance: "ResultExplorerInstance | None" = None,
        verify_ssl: bool = True,
    ) -> None:
        """Initialize the client and connect to Result Explorer.

        Parameters
        ----------
        session_id : str
            Unique identifier for the Result Explorer session.
        host : str, optional
            Hostname or IP address of the Result Explorer API. Default is "localhost".
        grpc_port : int, optional
            Port number for the gRPC API. Default is 50000.
        grpc_resource_name : str, optional
            Resource name for the gRPC connection, used for routing via RCS on HPS.
        ca_cert_path : str | Path, optional
            Path to CA certificate for secure gRPC connection.
            If not provided, ``insecure=True`` must be set.
        insecure : bool, optional
            If ``True``, use an unencrypted gRPC channel and
            ignore ``ca_cert_path``. Issues an
            ``UnsecureConnectionWarning``. Default is ``False``.
        custom_headers : list of (str, str) tuples, optional
            Custom headers to include in gRPC requests,
            in addition to the session ID. Example: [("x-custom-header", "value")].
        instance : ResultExplorerInstance, optional
            Result Explorer instance to tie the client lifetime to. When the client
            is destroyed, the instance will be stopped as well.
        verify_ssl : bool, optional
            If ``False``, skip verification of the server certificate: the
            certificate presented by the server is downloaded when connecting and
            trusted as-is (trust on first use). The connection is still encrypted,
            but it is not protected against man-in-the-middle attacks. Useful for
            servers using self-signed certificates. ``ca_cert_path`` is ignored and
            an ``UnsecureConnectionWarning`` is issued. Has no effect when
            ``insecure=True``. Default is ``True``.

        """
        self._host = host
        self._grpc_port = grpc_port
        self._session_id = session_id
        self._ca_cert_path = ca_cert_path
        self._insecure = insecure
        self._instance = instance
        self._grpc_metadata = [("x-session-id", self._session_id)]
        self._grpc_resource_name = grpc_resource_name
        if self._grpc_resource_name:
            self._grpc_metadata.append(("x-resource-name", self._grpc_resource_name))
        if custom_headers:
            self._grpc_metadata.extend(custom_headers)

        target = f"{self._host}:{self._grpc_port}"
        channel_options = (("grpc.max_receive_message_length", -1),)

        wrapper_metadata = self._grpc_metadata

        if insecure:
            msg = f"Using an insecure gRPC channel, unencrypted communication with {target}."
            warnings.warn(
                msg,
                UnsecureConnectionWarning,
                stacklevel=2,
            )
            self._channel = grpc.insecure_channel(target, options=channel_options)
        else:
            if not verify_ssl:
                msg = (
                    f"Server certificate verification is disabled for {target}. "
                    "The certificate presented by the server is trusted without verification."
                )
                warnings.warn(msg, UnsecureConnectionWarning, stacklevel=2)
                trusted_ca = _fetch_server_certificate(self._host, self._grpc_port)
            elif ca_cert_path is not None:
                with open(ca_cert_path, "rb") as f:
                    trusted_ca = f.read()
            else:
                # if no CA certificate path is provided, use the default system CA certificates
                certs = ssl.create_default_context().get_ca_certs(True)
                trusted_ca = "".join(ssl.DER_cert_to_PEM_cert(cert) for cert in certs).encode(
                    "utf-8"
                )
            ssl_credentials = grpc.ssl_channel_credentials(root_certificates=trusted_ca)
            self._channel = grpc.secure_channel(target, ssl_credentials, options=channel_options)

        # Wrap stubs to handle errors in a centralized way
        # To enable autocompletion on the stubs, we use a 'wrong' type annotation.
        self._solution_stub: solution_pb2_grpc.SolutionServiceStub = GrpcStubWrapper(
            solution_pb2_grpc.SolutionServiceStub(self._channel),
            metadata=wrapper_metadata,
        )  # type: ignore
        self._workspace_stub: workspace_pb2_grpc.WorkspaceServiceStub = GrpcStubWrapper(
            workspace_pb2_grpc.WorkspaceServiceStub(self._channel),
            metadata=wrapper_metadata,
        )  # type: ignore
        self._app_stub: app_pb2_grpc.AppServiceStub = GrpcStubWrapper(
            app_pb2_grpc.AppServiceStub(self._channel),
            metadata=wrapper_metadata,
        )  # type: ignore
        self._filesystem_stub: filesystem_pb2_grpc.FilesystemServiceStub = GrpcStubWrapper(
            filesystem_pb2_grpc.FilesystemServiceStub(self._channel),
            metadata=wrapper_metadata,
        )  # type: ignore
        self._hps_filesystem_stub: filesystem_pb2_grpc.HpsFilesystemServiceStub = GrpcStubWrapper(
            filesystem_pb2_grpc.HpsFilesystemServiceStub(self._channel),
            metadata=wrapper_metadata,
        )  # type: ignore

        self._default_result_provider: str | None = DEFAULT_RESULT_PROVIDER

        self._app_info: models.AppInfo | None = None

        try:
            self._check_compatibility()
        except BaseException:
            # The client is unusable; close the channel so gRPC stops reconnecting in the background
            self._channel.close()
            raise

    def _check_compatibility(self) -> None:
        """Check the compatibility of the client with the server."""
        version = self.app_info.version
        if version == "2026.7.0":
            raise ResultExplorerError("Incompatible Result Explorer version detected: 2026.7.0.")

    def __del__(self) -> None:
        """Clean up resources when client is destroyed."""
        try:
            if self._instance is not None:
                self._instance.stop()
        except Exception:
            pass

    def __str__(self) -> str:
        """Return a user-friendly string representation of the client."""
        web_info = ""
        instance_type = "External Connection"

        if self._instance is not None:
            instance_type = "Managed"
            web_info = f"\n  Web UI: {self._instance.web_url}" if self._instance.web_url else ""

        return (
            f"Result Explorer Client\n"
            f"  Instance Type: {instance_type}\n"
            f"  Host: {self._host}:{self._grpc_port}\n"
            f"  Session: {self._session_id}{web_info}"
        )

    @property
    def instance(self) -> "ResultExplorerInstance | None":
        """Get the Result Explorer instance.

        Returns
        -------
        ResultExplorerInstance or None
            The Result Explorer instance if one is attached, None otherwise.

        """
        return self._instance

    @property
    def web_url(self) -> str | None:
        """Get the web UI URL.

        Returns
        -------
        str or None
            The URL of the web UI if an instance is attached and launched, None otherwise.

        """
        return self._instance.web_url if self._instance else None

    @property
    def web_session(self) -> "ResultExplorerWebSession | None":
        """Get the web session.

        Returns
        -------
        ResultExplorerWebSession or None
            The web session if an instance is attached, None otherwise.

        """
        return self._instance.web_session if self._instance else None

    def stop(self) -> None:
        """Stop the Result Explorer instance.

        Only effective if the client was created with an attached instance.
        """
        if self._instance is not None:
            self._instance.stop()
            self._instance = None

    def _get_result_provider_name(
        self, result_provider: str | models.ResultProvider | None = None
    ) -> str:
        """Normalize result provider parameter to a provider name string."""
        if result_provider is None:
            return self.default_result_provider
        if isinstance(result_provider, models.ResultProvider):
            return result_provider.name
        return result_provider

    @property
    def default_result_provider(self) -> str:
        """Get the default result provider name."""
        if self._default_result_provider is None:
            raise ValueError("No default result provider set.")
        return self._default_result_provider

    @default_result_provider.setter
    def default_result_provider(self, value: str) -> None:
        """Set the default result provider name."""
        # validate that the provided value is in the list of available result providers
        available_providers = self.list_result_providers()
        if value not in [rp.name for rp in available_providers]:
            raise ValueError(
                f"Result provider '{value}' not found."
                f" Available providers: {[rp.name for rp in available_providers]}"
            )
        self._default_result_provider = value

    @classmethod
    def connect_with_token(
        cls, token: str, ca_cert_path: str | None = None, verify_ssl: bool = True
    ) -> "Client":
        """Connect with a base64 encoded json object that contains the connection info.

        Parameters
        ----------
        token : str
            Base64 encoded connection token.
        ca_cert_path : str, optional
            Path to CA certificate for secure gRPC connection. Overrides the
            CA certificate path contained in the token, if any.
        verify_ssl : bool, optional
            If ``False``, trust the certificate presented by the server without
            verifying it (for example, a self-signed certificate). See
            :class:`Client` for details. Default is ``True``.

        Returns
        -------
        Client
            Connected client.

        """
        decoded_bytes = base64.b64decode(token)
        json_string = decoded_bytes.decode("utf-8")
        connection_token = ConnectionToken.create(json.loads(json_string))
        # Host and port presence is validated by ConnectionToken
        url = urlsplit(connection_token.grpc_base_url)
        assert url.hostname is not None  # noqa: S101
        assert url.port is not None  # noqa: S101
        # gRPC targets require brackets around IPv6 addresses
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        hps_data = connection_token.hps_data
        return cls(
            host=host,
            grpc_port=url.port,
            grpc_resource_name=hps_data.grpc_resource_name if hps_data else None,
            session_id=connection_token.session_id,
            ca_cert_path=ca_cert_path
            if ca_cert_path is not None
            else connection_token.ca_cert_path,
            insecure=(url.scheme == "http") if ca_cert_path is None else False,
            verify_ssl=verify_ssl,
        )

    @property
    def connection_token(self) -> str:
        """Get a base64 encoded json object that contains the connection info."""
        protocol = "http" if self._insecure else "https"
        connection_token = ConnectionToken(
            grpc_base_url=f"{protocol}://{self._host}:{self._grpc_port}",
            hps_data=HpsData(self._grpc_resource_name) if self._grpc_resource_name else None,
            session_id=self._session_id,
            ca_cert_path=str(self._ca_cert_path) if self._ca_cert_path is not None else None,
        )
        json_string = json.dumps(connection_token.to_dict())
        encoded_bytes = base64.b64encode(json_string.encode("utf-8"))
        return encoded_bytes.decode("utf-8")

    def ls(
        self,
        path: str | Path,
        result_provider: str | models.ResultProvider | None = None,
        depth: int = 0,
    ) -> list[models.FSItem]:
        """List items in a result provider's file system.

        Parameters
        ----------
        path : str
            File system path to list.
        result_provider : str or ResultProvider, optional
            Name of the result provider or ResultProvider object.
            If None, uses the default result provider.
        depth : int, optional
            Maximum depth to traverse. Default is 0.

        Returns
        -------
        list[FSItem]
            List of file system items at the specified path.

        """
        rp_name = self._get_result_provider_name(result_provider)
        req = models.LsRequest(result_provider_name=rp_name, path=str(path), max_depth=depth)
        res = self._filesystem_stub.Ls(req)
        return list(res.items)

    def hps_ls(
        self,
        path: str,
        result_provider: str | models.ResultProvider | None = None,
    ) -> list[models.HpsFSItem]:
        """List entities in the HPS file system of the result provider.

        Parameters
        ----------
        path : str
            Path in the HPS file system to list. Use "/" for root.
            Otherwise, the path should be in the format "/project_id/job_id/task_id/file_id".
        result_provider : str or ResultProvider, optional
            Name of the result provider or ResultProvider object.
            If None, uses the default result provider.

        Returns
        -------
        list[HpsFSItem]
            List of items in the HPS file system.

        """
        rp_name = self._get_result_provider_name(result_provider)
        req = models.LsRequest(result_provider_name=rp_name, path=path)
        res = self._hps_filesystem_stub.Ls(req)
        return list(res.items)

    def _get_file_content(
        self,
        path: str | Path,
        result_provider: str | models.ResultProvider | None = None,
        lines_offset: int = 0,
    ) -> str:
        rp_name = self._get_result_provider_name(result_provider)
        req = models.TailRequest(
            result_provider_name=rp_name, path=str(path), lines_offset=lines_offset
        )
        res = self._filesystem_stub.Tail(req)
        return res.content

    # ----------- Solution methods ----------------
    def create_solution(
        self,
        name: str,
        file_path: str | Path,
        result_provider: str | models.ResultProvider | None = None,
        split_mesh_options: models.SplitMeshOptions | None = None,
    ) -> Solution:
        """Create a solution based on a file path. The file must be accessible by the server.

        Parameters
        ----------
        name : str
            Name of the solution to create.
        file_path : str | Path
            Path to the result file. Must be accessible by the server.
        result_provider : str or ResultProvider, optional
            Name of the result provider or ResultProvider object.
            If None, uses the default result provider.
        split_mesh_options : SplitMeshOptions, optional
            Options for splitting the mesh.

        Returns
        -------
        Solution
            The newly created solution.

        """
        rp_name = self._get_result_provider_name(result_provider)
        file = models.File(path=str(file_path))
        split_mesh_options = split_mesh_options or models.SplitMeshOptions(auto_split_mesh=True)
        sol = models.SolutionCreate(
            result_provider_name=rp_name,
            name=name,
            files=[file],
            split_mesh_options=split_mesh_options,
        )
        pb_sol = self._solution_stub.Create(sol)
        return Solution(pb_sol, self)

    def create_hps_solution(
        self,
        name: str,
        project_id: str,
        task_id: str,
        file_id: str,
        result_provider: str | models.ResultProvider | None = None,
        split_mesh_options: models.SplitMeshOptions | None = None,
    ) -> Solution:
        """Create a solution based on a file in the HPS file system of the result provider.

        Parameters
        ----------
        name : str
            Name of the solution to create.
        project_id : str
            HPS project ID where the file is located.
        task_id : str
            HPS task ID where the file is located.
        file_id : str
            HPS file ID of the file to load.
        result_provider : str or ResultProvider, optional
            Name of the result provider or ResultProvider object.
            If None, uses the default result provider.
            Must have an hps_url defined.
        split_mesh_options : SplitMeshOptions, optional
            Options for splitting the mesh.

        Returns
        -------
        Solution
            The newly created solution.

        """
        if isinstance(result_provider, models.ResultProvider):
            rp = result_provider
        else:
            rp_name = self._get_result_provider_name(result_provider)
            rps = self.list_result_providers()
            found = next((p for p in rps if p.name == rp_name), None)
            if found is None:
                raise ValueError(
                    f"Result provider '{rp_name}' not found. "
                    f"Available providers: {[p.name for p in rps]}"
                )
            rp = found

        if not rp.hps_url:
            raise ValueError(
                f"Result provider '{result_provider}' does not have an hps_url defined."
            )

        split_mesh_options = split_mesh_options or models.SplitMeshOptions(auto_split_mesh=True)
        files = models.HpsFiles(
            hps_url=rp.hps_url,
            project_id=project_id,
            files=[
                models.HpsFile(
                    task_id=task_id,
                    file_id=file_id,
                )
            ],
        )
        sol = models.SolutionCreate(
            result_provider_name=rp.name,
            name=name,
            hps_files=files,
            split_mesh_options=split_mesh_options,
        )
        pb_sol = self._solution_stub.Create(sol)
        return Solution(pb_sol, self)

    def list_solutions(self) -> list[Solution]:
        """List all solutions in the session.

        Returns
        -------
        list[Solution]
            List of all solutions.

        """
        pb_list = self._solution_stub.List(models.Empty())
        return [Solution(s, self) for s in pb_list.solutions]

    def delete_solution(self, solution: Solution | str) -> None:
        """Delete a solution. Can pass Solution object or ID string."""
        solution_id = solution.id if isinstance(solution, Solution) else solution
        self._solution_stub.Delete(models.ResourceId(id=solution_id))

    def get_solution(self, solution_id: str) -> Solution:
        """Get a solution by ID.

        Parameters
        ----------
        solution_id : str
            ID of the solution to retrieve.

        Returns
        -------
        Solution
            The requested solution.

        """
        pb_sol = self._solution_stub.Get(models.ResourceId(id=solution_id))
        return Solution(pb_sol, self)

    # ----------- Workspace management ----------------

    def _create_workspace(self, name: str) -> Workspace:
        pb_ws = self._workspace_stub.Create(models.WorkspaceCreate(name=name))
        return Workspace(pb_ws, self)

    def create_workspace(self, name: str, rows: int = 1, cols: int = 1) -> Workspace:
        """Create a new workspace.

        If rows and cols are both 1, creates a single viewport.
        Otherwise creates a grid layout of viewports.
        """
        return _create_grid_workspace(self, name, rows, cols)

    def get_workspace(self, workspace_id: str) -> Workspace:
        """Get a workspace by ID.

        Parameters
        ----------
        workspace_id : str
            ID of the workspace to retrieve.

        Returns
        -------
        Workspace
            The requested workspace.

        """
        pb_ws = self._workspace_stub.Get(models.ResourceId(id=workspace_id))
        return Workspace(pb_ws, self)

    def list_workspaces(self) -> list[Workspace]:
        """List all workspaces in the session.

        Returns
        -------
        list[Workspace]
            List of all workspaces.

        """
        pb_list = self._workspace_stub.List(models.Empty())
        return [Workspace(w, self) for w in pb_list.workspaces]

    def delete_workspace(self, workspace: str | Workspace) -> None:
        """Delete a workspace.

        Parameters
        ----------
        workspace : str or Workspace
            Workspace ID or Workspace object to delete.

        """
        workspace_id = workspace.id if isinstance(workspace, Workspace) else workspace
        self._workspace_stub.Delete(models.ResourceId(id=workspace_id))

    def delete_viewport(self, viewport: str | Viewport) -> None:
        """Delete a viewport.

        Parameters
        ----------
        viewport : str or Viewport
            Viewport ID or Viewport object to delete.

        """
        viewport_id = viewport.id if isinstance(viewport, Viewport) else viewport
        self._workspace_stub.DeleteViewport(models.ResourceId(id=viewport_id))

    def import_workspace_from_template(
        self,
        path: str | Path,
        *,
        workspace_name: str,
        solutions: list[models.WorkspaceImportRequest.SolutionInfo],
        use_camera_position: bool | None = None,
        use_time_freq: bool | None = None,
        use_body_visibility: bool | None = None,
    ) -> Workspace:
        """Create a workspace by importing a template file.

        Parameters
        ----------
        path : str | Path
            Path to the workspace template file (.rxwt).
        workspace_name : str
            Name for the new workspace.
        solutions : list[WorkspaceImportRequest.SolutionInfo]
            Solution bindings to use when importing.
        use_camera_position : bool, optional
            Whether to restore the camera position from the template.
        use_time_freq : bool, optional
            Whether to restore the time/frequency setting from the template.
        use_body_visibility : bool, optional
            Whether to restore body visibility from the template.

        Returns
        -------
        Workspace
            The newly created workspace.

        """
        return Workspace.import_from_template(
            self,
            path,
            workspace_name=workspace_name,
            solutions=solutions,
            use_camera_position=use_camera_position,
            use_time_freq=use_time_freq,
            use_body_visibility=use_body_visibility,
        )

    # ----------- App management ----------------
    def list_result_providers(self) -> list[models.ResultProvider]:
        """List all registered result providers.

        Returns
        -------
        list[ResultProvider]
            List of all result providers.

        """
        r = self._app_stub.ListResultProviders(models.Empty())
        return list(r.result_providers)

    def create_result_provider(self, name: str, url: str) -> models.ResultProvider:
        """Create a new result provider.

        Parameters
        ----------
        name : str
            Name of the result provider.
        url : str
            URL of the result provider.

        Returns
        -------
        ResultProvider
            The newly created result provider.

        """
        req = models.CreateResultProviderRequest(name=name, url=url)
        return self._app_stub.CreateResultProvider(req)

    def delete_result_provider(self, result_provider: str | models.ResultProvider) -> None:
        """Delete a result provider.

        Parameters
        ----------
        result_provider : str or ResultProvider
            Name or ResultProvider object to delete.

        """
        rp_name = (
            result_provider.name
            if isinstance(result_provider, models.ResultProvider)
            else result_provider
        )
        self._app_stub.DeleteResultProvider(models.DeleteResultProviderRequest(name=rp_name))

    def authenticate_result_provider(
        self, token: str, result_provider: str | models.ResultProvider | None = None
    ) -> None:
        """Authenticate with a result provider.

        Parameters
        ----------
        token : str
            Authentication token for the result provider.
        result_provider : str or ResultProvider, optional
            Name or ResultProvider object. If None, uses the
            default result provider.

        """
        rp_name = self._get_result_provider_name(result_provider)
        req = models.AuthenticateResultProviderRequest(result_provider_name=rp_name, token=token)
        self._app_stub.AuthenticateResultProvider(req)

    @property
    def app_info(self) -> models.AppInfo:
        """Get application information.

        Returns
        -------
        AppInfo
            Application information and metadata.

        """
        if self._app_info is None:
            app_info: models.AppInfo = self._app_stub.GetAppInfo(models.Empty())
            self._app_info = app_info
        return self._app_info

    def app_settings(self) -> models.AppSettings:
        """Get current application settings.

        Returns
        -------
        AppSettings
            Current application settings.

        """
        return self._app_stub.GetAppSettings(models.Empty())

    def update_app_settings(self, settings: models.AppSettings) -> models.AppSettings:
        """Update application settings.

        Parameters
        ----------
        settings : AppSettings
            New application settings to apply.

        Returns
        -------
        AppSettings
            Updated application settings.

        """
        return self._app_stub.UpdateAppSettings(settings)

    def save_session(
        self,
        path: str | Path,
        *,
        workspace_ids: list[str] | None = None,
        include_cached_data: bool = True,
        only_cache_visible_views: bool = False,
        compression_level: int = 1,
        precision: models.GraphicsPrecision.ValueType = (
            models.GraphicsPrecision.GRAPHICS_PRECISION_FULL
        ),
    ) -> None:
        """Stream the current session to a ZIP-based session file.

        Parameters
        ----------
        path : str | Path
            Local destination path. The ``.rxs`` extension is appended
            if missing. An existing file is replaced only on success.
        workspace_ids : list[str], optional
            IDs of workspaces to include. Defaults to ``None``,
            which includes all workspaces. An explicit list must
            contain at least one workspace ID.
        include_cached_data : bool, optional
            Include cached view data. Defaults to ``True``.
        only_cache_visible_views : bool, optional
            Cache only visible views when including cached data.
            Defaults to ``False``.
        compression_level : int, optional
            ZIP compression level for cached graphics, from 0 to 9.
            Defaults to 1. Use 0 for no compression.
        precision : models.GraphicsPrecision.ValueType, optional
            A ``models.GraphicsPrecision`` value. Defaults to full.

        Raises
        ------
        ValueError
            If ``workspace_ids`` is an empty list.

        Examples
        --------
        >>> client.save_session("session.rxs")  # doctest: +SKIP

        """
        if workspace_ids is not None and not workspace_ids:
            raise ValueError("workspace_ids must not be empty.")
        if workspace_ids is None:
            workspace_ids = [workspace.id for workspace in self.list_workspaces()]
        request = models.SaveSessionRequest(
            workspace_ids=workspace_ids,
            include_cached_data=include_cached_data,
            only_cache_visible_views=only_cache_visible_views,
            compression_level=compression_level,
            precision=precision,
        )
        path = Path(path)
        if path.suffix != RX_SESSION_EXTENSION:
            path = path.with_suffix(path.suffix + RX_SESSION_EXTENSION)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as session_file:
                temporary_path = Path(session_file.name)
                for chunk in self._app_stub.SaveSessionStream(request):
                    session_file.write(chunk.data)
            temporary_path.replace(path)
        except grpc.RpcError as error:
            raise ResultExplorerError.from_grpc_error(error) from None
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def open_session(self, path: str | Path, *, read_only: bool = False) -> None:
        """Upload and open a ZIP or legacy JSON session file.

        Parameters
        ----------
        path : str | Path
            Local session file with the ``.rxs`` extension.
        read_only : bool, optional
            Open the session in read-only mode. Defaults to ``False``.

        Examples
        --------
        >>> client.open_session("session.rxs")  # doctest: +SKIP

        """
        path = Path(path)
        if path.suffix != RX_SESSION_EXTENSION:
            raise ValueError(f"Session file should have '{RX_SESSION_EXTENSION}' extension.")
        with path.open("rb") as session_file:

            def requests() -> Iterator[models.OpenSessionRequest]:
                yield models.OpenSessionRequest(
                    options=models.SessionImportOptions(read_only=read_only)
                )
                while data := session_file.read(_READ_BYTES_SIZE):
                    yield models.OpenSessionRequest(data=data)

            try:
                self._app_stub.OpenSessionStream(requests())
            except grpc.RpcError as error:
                raise ResultExplorerError.from_grpc_error(error) from None


def _create_grid_workspace(client: Client, name: str | None, rows: int, cols: int) -> Workspace:
    if rows < 1 or cols < 1:
        raise ValueError("rows and cols must be >= 1")

    workspace = client._create_workspace(name=name or f"{cols}x{rows} Grid Workspace")

    if rows == 1 and cols == 1:
        return workspace

    column_viewports = [workspace.viewports[0]]
    for _ in range(cols - 1):
        source_column = column_viewports[-1]
        remaining_columns = cols - len(column_viewports)
        split_size = 100.0 * remaining_columns / (remaining_columns + 1)
        next_column = workspace.create_viewport(
            viewport=source_column,
            direction=models.ViewportDirection.VIEWPORT_DIRECTION_RIGHT,
            size=split_size,
        )
        column_viewports.append(next_column)

    for column in column_viewports:
        parent = column
        for current_rows in range(1, rows):
            remaining_rows = rows - current_rows
            split_size = 100.0 * remaining_rows / (remaining_rows + 1)
            parent = workspace.create_viewport(
                viewport=parent,
                direction=models.ViewportDirection.VIEWPORT_DIRECTION_BOTTOM,
                size=split_size,
            )

    workspace = client.get_workspace(workspace.id)  # refresh workspace to get all viewports

    return workspace
