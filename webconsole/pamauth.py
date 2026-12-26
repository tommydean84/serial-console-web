"""Minimal PAM password check via ctypes (no extra packages).

Only usable as root (pam_unix needs /etc/shadow); the web service calls it
through the socket-activated auth helper, never directly.
"""

from ctypes import (CDLL, CFUNCTYPE, POINTER, Structure, byref, c_char_p, c_int, c_size_t,
                    c_void_p, cast, sizeof)
from ctypes.util import find_library

PAM_PROMPT_ECHO_OFF = 1
PAM_PROMPT_ECHO_ON = 2
PAM_ERROR_MSG = 3
PAM_TEXT_INFO = 4
PAM_SUCCESS = 0


class PamHandle(Structure):
    _fields_ = [("handle", c_void_p)]


class PamMessage(Structure):
    _fields_ = [("msg_style", c_int), ("msg", c_char_p)]


class PamResponse(Structure):
    _fields_ = [("resp", c_void_p), ("resp_retcode", c_int)]


CONV_FUNC = CFUNCTYPE(c_int, c_int, POINTER(POINTER(PamMessage)),
                      POINTER(POINTER(PamResponse)), c_void_p)


class PamConv(Structure):
    _fields_ = [("conv", CONV_FUNC), ("appdata_ptr", c_void_p)]


_libc = CDLL(find_library("c"))
_libc.calloc.restype = c_void_p
_libc.calloc.argtypes = [c_size_t, c_size_t]
_libc.strdup.restype = c_void_p
_libc.strdup.argtypes = [c_char_p]

_libpam = None


def _pam():
    global _libpam
    if _libpam is None:
        name = find_library("pam")
        if not name:
            raise OSError("libpam not found")
        lib = CDLL(name)
        lib.pam_start.restype = c_int
        lib.pam_start.argtypes = [c_char_p, c_char_p, POINTER(PamConv), POINTER(PamHandle)]
        lib.pam_authenticate.restype = c_int
        lib.pam_authenticate.argtypes = [PamHandle, c_int]
        lib.pam_acct_mgmt.restype = c_int
        lib.pam_acct_mgmt.argtypes = [PamHandle, c_int]
        lib.pam_end.restype = c_int
        lib.pam_end.argtypes = [PamHandle, c_int]
        lib.pam_strerror.restype = c_char_p
        lib.pam_strerror.argtypes = [PamHandle, c_int]
        _libpam = lib
    return _libpam


def authenticate(username, password, service="webconsole"):
    """Return (ok, message)."""
    lib = _pam()
    user_b = username.encode("utf-8")
    pass_b = password.encode("utf-8")

    @CONV_FUNC
    def conv(n_messages, messages, p_response, app_data):
        addr = _libc.calloc(n_messages, sizeof(PamResponse))
        if not addr:
            return 5  # PAM_BUF_ERR
        p_response[0] = cast(addr, POINTER(PamResponse))
        for i in range(n_messages):
            style = messages[i].contents.msg_style
            if style == PAM_PROMPT_ECHO_OFF:
                p_response.contents[i].resp = _libc.strdup(pass_b)
            elif style == PAM_PROMPT_ECHO_ON:
                p_response.contents[i].resp = _libc.strdup(user_b)
            p_response.contents[i].resp_retcode = 0
        return PAM_SUCCESS

    handle = PamHandle()
    pc = PamConv(conv, 0)
    rc = lib.pam_start(service.encode(), user_b, byref(pc), byref(handle))
    if rc != PAM_SUCCESS:
        return False, "pam_start failed (%d)" % rc
    try:
        rc = lib.pam_authenticate(handle, 0)
        if rc == PAM_SUCCESS:
            rc = lib.pam_acct_mgmt(handle, 0)
        msg = (lib.pam_strerror(handle, rc) or b"").decode("utf-8", "replace")
        return rc == PAM_SUCCESS, msg
    finally:
        lib.pam_end(handle, rc)


__all__ = ["authenticate"]
