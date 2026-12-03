/*
 * RP1210 API for Linux, as implemented by linux_rp1210 (lrp1210.so).
 *
 * Function set and parameter lists follow TMC RP1210E, including its non-Windows (UNIX) addendum:
 * HWND becomes unsigned long, the library is a shared object loaded with dlopen()/dlsym().
 * TMC does not consider any non-Windows implementation RP1210-compliant.
 *
 * Copyright 2026 UncleAndy123. GPL-3.0-or-later.
 */
#ifndef LINUX_RP1210_H
#define LINUX_RP1210_H

#ifdef __cplusplus
extern "C" {
#endif

typedef unsigned long HWND;
typedef unsigned char U8;

short RP1210_ClientConnect(HWND hwndClient, short nDeviceID, const char *fpchProtocol, int nTxBufferSize,
                           int nRcvBufferSize, short nIsAppPacketizingIncomingMsgs);
short RP1210_ClientDisconnect(short nClientID);
short RP1210_SendMessage(short nClientID, U8 *fpchClientMessage, short nMessageSize, short nNotifyStatusOnTx,
                         short nBlockOnSend);
short RP1210_ReadMessage(short nClientID, U8 *fpchAPIMessage, short nBufferSize, short nBlockOnRead);
short RP1210_SendCommand(short nCommandNumber, short nClientID, U8 *fpchClientCommand, short nMessageSize);
void RP1210_ReadVersion(char *fpchDLLMajorVersion, char *fpchDLLMinorVersion, char *fpchAPIMajorVersion,
                        char *fpchAPIMinorVersion);
short RP1210_ReadDetailedVersion(short nClientID, char *fpchAPIVersionInfo, char *fpchDLLVersionInfo,
                                 char *fpchFWVersionInfo);
short RP1210_GetErrorMsg(short ErrorCode, char *fpchDescription, short nClientID);
short RP1210_GetLastErrorMsg(short ErrorCode, int *SubErrorCode, char *fpchDescription, short nClientID);
short RP1210_GetHardwareStatus(short nClientID, U8 *fpchClientInfo, short nInfoSize, short nBlockOnRequest);
short RP1210_GetHardwareStatusEx(short nClientID, U8 *fpchClientInfo);
short RP1210_Ioctl(short nClientID, int nIoctlID, void *pInput, void *pOutput);

/* blocking */
#define NON_BLOCKING_IO 0
#define BLOCKING_IO 1
#define BLOCK_INFINITE 0

/* SendCommand numbers implemented for CAN */
#define RP1210_Reset_Device 0
#define RP1210_Set_All_Filters_States_to_Pass 3
#define RP1210_Set_Message_Filtering_For_J1939 4
#define RP1210_Set_Message_Filtering_For_CAN 5
#define RP1210_Echo_Transmitted_Messages 16
#define RP1210_Set_All_Filters_States_to_Discard 17
#define RP1210_Set_Message_Receive 18
#define RP1210_Protect_J1939_Address 19
#define RP1210_Set_Broadcast_For_CAN 21
#define RP1210_Set_Broadcast_For_J1939 22
#define RP1210_Set_J1939_Filter_Type 25
#define RP1210_Set_CAN_Filter_Type 26
#define RP1210_Set_J1939_Interpacket_Time 27
#define RP1210_Set_MaxErrorMsgSize 28
#define RP1210_Disallow_Further_Connections 29
#define RP1210_Release_J1939_Address 31
#define RP1210_Set_J1939_Baud 37
#define RP1210_Flush_Tx_Rx_Buffers 39
#define RP1210_Get_Protocol_Connection_Speed 45
#define RP1210_Set_CAN_Baud 47
#define RP1210_Get_Wireless_State 48
#define RP1210_Set_BlockTimeout 215

#define STANDARD_CAN 0
#define EXTENDED_CAN 1
#define ECHO_OFF 0
#define ECHO_ON 1
#define RECEIVE_OFF 0
#define RECEIVE_ON 1
#define FILTER_INCLUSIVE 0
#define FILTER_EXCLUSIVE 1
#define ADD_LIST 1
#define VIEW_B_LIST 2
#define DESTROY_LIST 3
#define REMOVE_ENTRY 4
#define LIST_LENGTH 5
#define CHANGE_BAUD_NOW 0
#define RP1210_BAUD_250k 5
#define RP1210_BAUD_500k 6
#define CONNECTED_WIRED 0
#define FILTER_PGN 0x01
#define FILTER_SOURCE 0x04
#define FILTER_DESTINATION 0x08
#define BLOCK_UNTIL_DONE 0
#define RETURN_BEFORE_COMPLETION 2

/* error codes */
#define ERR_DLL_NOT_INITIALIZED 128
#define ERR_INVALID_CLIENT_ID 129
#define ERR_CLIENT_ALREADY_CONNECTED 130
#define ERR_CLIENT_AREA_FULL 131
#define ERR_FREE_MEMORY 132
#define ERR_NOT_ENOUGH_MEMORY 133
#define ERR_INVALID_DEVICE 134
#define ERR_DEVICE_IN_USE 135
#define ERR_INVALID_PROTOCOL 136
#define ERR_TX_QUEUE_FULL 137
#define ERR_TX_QUEUE_CORRUPT 138
#define ERR_RX_QUEUE_FULL 139
#define ERR_RX_QUEUE_CORRUPT 140
#define ERR_MESSAGE_TOO_LONG 141
#define ERR_HARDWARE_NOT_RESPONDING 142
#define ERR_COMMAND_NOT_SUPPORTED 143
#define ERR_INVALID_COMMAND 144
#define ERR_TXMESSAGE_STATUS 145
#define ERR_ADDRESS_CLAIM_FAILED 146
#define ERR_CLIENT_DISCONNECTED 148
#define ERR_CODE_NOT_FOUND 154
#define ERR_MULTIPLE_CLIENTS_CONNECTED 156
#define ERR_ADDRESS_NEVER_CLAIMED 157
#define ERR_MESSAGE_NOT_SENT 159
#define ERR_MAX_FILTERS_EXCEEDED 161
#define ERR_CANNOT_SET_CAN_BAUDRATE 224
#define ERR_CANNOT_CLAIM_BROADCAST_ADDRESS 225
#define ERR_OUT_OF_ADDRESS_RESOURCES 226
#define ERR_ADDRESS_RELEASE_FAILED 227
#define ERR_ADAPTER_NOT_RESPONDING 453
#define ERR_MULTIPLE_CONNECTIONS_NOT_ALLOWED_NOW 455
#define ERR_J1939_BAUD_SET_NONSTANDARD 457
#define ERR_CANNOT_DETERMINE_BAUD_RATE 603

#ifdef __cplusplus
}
#endif
#endif
