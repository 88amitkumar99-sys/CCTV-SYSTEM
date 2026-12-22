class RPCError(Exception):
    pass
class SessionPasswordNeededError(RPCError):
    pass
class PhoneCodeInvalidError(RPCError):
    pass
class FloodWaitError(RPCError):
    seconds = 1
