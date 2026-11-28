# colorscheme greenvision dark

import blpapi
import datetime as dt
import time
import sys
from loguru import logger
from bloomberg_pb2 import Topic
from bloomberg_pb2 import FieldVal, FieldVals, Status
from bloomberg_pb2 import BarVals, barType
from bloomberg_pb2 import Status, statusType
from google.protobuf.struct_pb2 import Value
from google.protobuf.timestamp_pb2 import Timestamp as protoTimestamp
from responseParsers import (makeBarMessage, makeStatusMessage,
    makeTickMessage, makeTopicString)
from constants import HEARTBEAT_CID, HEARTBEAT_TOPIC

from rich.console import Console; console = Console() 


class EventRouter(object):

    def __init__(self, parent):
        self.parent = parent

    def simplesend(self, cid, sendmsg):
        # send to one queue
        correlator = self.parent.correlators.get(cid)
        if not correlator:
            logger.warning(f"Correlator {cid} not found")
            return
        # runs on blpapi's dispatcher thread, and asyncio queues aren't thread-safe
        self.parent.loop.call_soon_threadsafe(correlator["q"].put_nowait, sendmsg)


    def getTimeStamp(self):
        return time.strftime("%Y-%m-%d %H:%M:%S")

    def processResponseEvent(self, event, partial):
        for msg in event:
            cid = msg.correlationId().value()
            logger.info((f"Received response to request {msg.getRequestId()} "
                        f"partial {partial}"))
            sendmsg = {"cid": cid, "partial": partial, "data": msg.toPy()}
            # now put message into correct asyncio queue. Ceremony here is because we're calling async from sync
            self.simplesend(cid, sendmsg)
            if not partial:   # then we're done with this so deleate the correlator entry
                self.parent.correlators.pop(cid, None)


    def isHeartbeat(self, msg):
        """ is this message for the server's own heartbeat subscription """
        cid = msg.correlationId()
        return cid is not None and cid.value() == HEARTBEAT_CID


    def processHeartbeatStatus(self, msg):
        """ log heartbeat subscription status; never routed to clients """
        try:
            msgtype = str(msg.messageType())
            if msgtype == "SubscriptionStarted":
                logger.success(f"Heartbeat subscription started: {HEARTBEAT_TOPIC}")
            elif msgtype == "SubscriptionFailure":
                logger.error(f"Heartbeat subscription failed: {msg.toPy()}")
            elif msgtype == "SubscriptionTerminated":
                logger.warning(f"Heartbeat subscription terminated: {msg.toPy()}")
            else:
                logger.info(f"Heartbeat subscription status: {msgtype}")
        except Exception as e:
            logger.error(f"Failed to process heartbeat status: {e}")


    def processSubscriptionStatus(self, event):
        for msg in event:
            if self.isHeartbeat(msg):
                self.processHeartbeatStatus(msg)
                continue
            cid, topic, topicStr = makeStatusMessage(msg, self.parent.correlators)
            match topic.status.statustype:
                case statusType.SubscriptionFailure:
                    logger.warning(f"Received subscription failure status: {topicStr}")
                    self.simplesend(cid, topic)
                    self.parent.correlators.pop(cid, None) # pop only after simplesend
                case statusType.SubscriptionStarted:
                    logger.success(f"Subscription started: {topicStr}")
                    self.simplesend(cid, topic)
                case statusType.SubscriptionTerminated:
                    logger.success(f"SubscriptionTerminated: {topicStr}")
                    self.simplesend(cid, topic)
                    self.parent.correlators.pop(cid, None)
                case _:
                    self.simplesend(cid, topic)


    def processMiscEvents(self, event):
        timestampdt = dt.datetime.strptime(self.getTimeStamp(), '%Y-%m-%d %H:%M:%S')
        for msg in event:
            cid, topic, topicStr = makeStatusMessage(msg, self.parent.correlators)
            statusstr = statusType.Name(topic.status.statustype)
            if statusstr == statusType.Name(statusType.SessionTerminated):
                logger.warning(f"{statusstr}")
                self.parent.sessionTerminatedCallback()
            else:
                logger.info(f"Received miscellaneous status: {statusstr}")


    def processSubscriptionDataEvent(self, event):
        """ 
        process subsription data message and put on queue
        """
        for msg in event:
            # heartbeat ---> must come first: makeTickMessage would KeyError on its cid
            if self.isHeartbeat(msg):
                self.parent.lastHeartbeat = time.monotonic()
                continue
            # bars --->
            msgtype = msg.messageType()
            if msgtype in (blpapi.Name("MarketBarUpdate"),
                           blpapi.Name("MarketBarStart"),
                           blpapi.Name("MarketBarEnd"),
                           blpapi.Name("MarketBarIntervalEnd")):
                cid, topic = makeBarMessage(msg, self.parent.correlators)
                self.simplesend(cid, topic)

            # subscription --->
            elif msgtype == blpapi.Name("MarketDataEvents"):
                cid, yesfoundfields, topic = makeTickMessage(msg, self.parent.correlators)
                if yesfoundfields:
                    self.simplesend(cid, topic)
            # something else --->
            else:
                logger.debug(f"!!!!!!!!!!!!!!!! Unknown message type {msgtype}") # DEBUG


    def processEvent(self, event, _session):
        """ event processing selector """
        try:
            sys.stdout.flush()
            match event.eventType():
                case blpapi.Event.PARTIAL_RESPONSE:
                    self.processResponseEvent(event, True)
                case blpapi.Event.RESPONSE:
                    self.processResponseEvent(event, False)
                case blpapi.Event.REQUEST_STATUS:
                    for msg in event:
                        if msg.messageType() == blpapi.Name("RequestFailure"):
                            cid = msg.correlationId().value()
                            reason = msg.getElement("reason")
                            logger.error(f"Request {cid} failed: {reason}")
                            self.simplesend(cid, {"cid": cid, "partial": False,
                                                  "error": str(reason)})
                            self.parent.correlators.pop(cid, None)
                case blpapi.Event.SUBSCRIPTION_DATA:
                    self.processSubscriptionDataEvent(event)
                case blpapi.Event.SUBSCRIPTION_STATUS:
                    self.processSubscriptionStatus(event)
                case _:
                    self.processMiscEvents(event)
        except blpapi.Exception as e:
            logger.warning(f"Failed to process event {event}: {e}")
        return False
