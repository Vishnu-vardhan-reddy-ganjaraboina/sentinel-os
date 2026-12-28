# Communication subsystem status

## Status

The communication subsystem is a planned architectural area, not an implemented messaging or transport service in this repository snapshot. The root README lists Communication as a subsystem in the product vision, but there is no importable `sentinel.communication` package, public communication API, message bus adapter, or supported external communication transport here.

## Existing adjacent infrastructure

The Kernel provides an in-process event bus for communication between registered services. The Control Plane provides a separate authenticated transport for supported local administrative commands. Neither should be represented as a general-purpose user messaging, email, telephony, or cross-device communication subsystem.

## Future design requirements

A future implementation should define explicit message schemas, sender and recipient identity, authorization, transport security, replay and delivery semantics, retention policy, audit behavior, and user consent. Network integrations must not be enabled merely by adding a transport client; each action requires a reviewed capability and policy boundary.
