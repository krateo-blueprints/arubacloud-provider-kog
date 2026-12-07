"""DATA for prune_kinds.py (#201): one row per kind. Adding a kind is adding a row, not code.

  kind        the CRD kind (also the RestDefinition's resource.kind)
  prov        directory under restdefinitions/ and samples/ (picks the ConfigMap)
  rd, cfg     RestDefinition file stem and the sample *Configuration file stem
  coll        the vendor collection path, {param} segments are wildcards for the stub
  parents     spec fields the path needs (projectId and the parent ids), given fake values
  drift       {dotted path from the item root: value} the stub plants at create time on an
              UPDATABLE field (one the update DTO lists), so GET-by-id differs from the spec
              and the controller issues an update
  spec        the CR spec body. Every leaf under metadata/properties carries a DISTINCT sentinel:
              *-KEEP on fields the update DTO lists, *-PRUNE on the fields the census says it
              omits (numbers and booleans are distinct per leaf where the type allows, and are
              still compared by path, with the create POST as the contrast control)
  control     True: a kind already measured (Image), run again as a positive control for the
              instrument in the same cluster; not part of the 10-kind scope

The CRs never carry a credential. VpnTunnel's properties.vpnClientSettings.psk.secret is left
out on purpose: the stub redacts any body key named `secret`, so a sentinel there would read as
CHANGED and tell us about the redaction, not about pruning.
"""

KEEP_LOC = {"value": "SENT-LOC-KEEP"}


def meta(kind, tag="SENT-TAG-KEEP", loc=True):
    m = {"name": "prune-" + kind.lower(), "tags": [tag]}
    if loc:
        m["location"] = dict(KEEP_LOC)
    return m


TABLE = [
    {"kind": "Backup", "prov": "storage", "rd": "backup", "cfg": "backup",
     "coll": "/projects/{p}/providers/Aruba.Storage/backups",
     "parents": {},
     "drift": {"properties.billingPeriod": "STUB-DRIFTED-BP"},
     "spec": {"metadata": meta("Backup"),
              "properties": {"billingPeriod": "SENT-BP-KEEP",
                             "type": "SENT-TYPE-PRUNE",
                             "sourceVolume": {"uri": "SENT-SRCVOL-PRUNE"},
                             "retentionDays": 77}}},
    {"kind": "BlockStorage", "prov": "storage", "rd": "blockstorage", "cfg": "blockstorage",
     "coll": "/projects/{p}/providers/Aruba.Storage/blockStorages",
     "parents": {},
     "drift": {"properties.dataCenter": "STUB-DRIFTED-DC"},
     "spec": {"metadata": meta("BlockStorage"),
              "properties": {"sizeGb": 4242, "billingPeriod": "SENT-BP-KEEP", "dataCenter": "SENT-DC-KEEP",
                             "type": "SENT-TYPE-PRUNE",
                             "snapshot": {"uri": "SENT-SNAP-PRUNE"},
                             "backup": {"uri": "SENT-BKP-PRUNE"},
                             "bootable": True,
                             "image": "SENT-IMAGE-PRUNE"}}},
    {"kind": "Snapshot", "prov": "storage", "rd": "snapshot", "cfg": "snapshot",
     "coll": "/projects/{p}/providers/Aruba.Storage/snapshots",
     "parents": {},
     "drift": {"properties.billingPeriod": "STUB-DRIFTED-BP"},
     "spec": {"metadata": meta("Snapshot"),
              "properties": {"billingPeriod": "SENT-BP-KEEP", "volume": {"uri": "SENT-VOL-PRUNE"}}}},
    {"kind": "KaasBackup", "prov": "container", "rd": "kaasbackup", "cfg": "kaasbackup",
     "coll": "/projects/{p}/providers/Aruba.Container/kaas/{k}/backups",
     "parents": {"kaasId": "stub-kaas"},
     "drift": {"properties.billingPeriod": "STUB-DRIFTED-BP"},
     "spec": {"metadata": meta("KaasBackup"),
              "properties": {"billingPeriod": "SENT-BP-KEEP", "type": "SENT-TYPE-PRUNE", "retentionDays": 78}}},
    {"kind": "Registry", "prov": "container", "rd": "registry", "cfg": "registry",
     "coll": "/projects/{p}/providers/Aruba.Container/registries",
     "parents": {},
     "drift": {"properties.size": "STUB-DRIFTED-SIZE"},
     "spec": {"metadata": meta("Registry"),
              "properties": {"preset": True,
                             "publicIp": {"uri": "SENT-PUBIP-KEEP"},
                             "subnet": {"uri": "SENT-SUBNET-PRUNE"},
                             "securityGroup": {"uri": "SENT-SG-PRUNE"},
                             "blockStorage": {"uri": "SENT-BS-PRUNE"},
                             "billingPlan": {"billingPeriod": "SENT-BPLAN-KEEP"},
                             "adminUser": {"username": "SENT-ADMIN-PRUNE"},
                             "size": "SENT-SIZE-KEEP"}}},
    {"kind": "SecurityGroup", "prov": "network", "rd": "securitygroup", "cfg": "securitygroup",
     "coll": "/projects/{p}/providers/Aruba.Network/vpcs/{v}/securityGroups",
     "parents": {"vpcId": "stub-vpc"},
     "drift": {"properties.default": False},
     "spec": {"metadata": meta("SecurityGroup"),
              "properties": {"default": True, "preset": True}}},
    {"kind": "Subnet", "prov": "network", "rd": "subnet", "cfg": "subnet",
     "coll": "/projects/{p}/providers/Aruba.Network/vpcs/{v}/subnets",
     "parents": {"vpcId": "stub-vpc"},
     "drift": {"properties.default": False},
     "spec": {"metadata": meta("Subnet"),
              "properties": {"default": True,
                             "type": "Basic",   # CRD enum (Basic|Advanced): not a free sentinel
                             "network": {"address": "SENT-NET-PRUNE"},
                             "dhcp": {"enabled": True,
                                      "range": {"start": "SENT-DHCP-START-PRUNE", "count": 79},
                                      "routes": [{"address": "SENT-ROUTE-ADDR-PRUNE", "gateway": "SENT-ROUTE-GW-PRUNE"}],
                                      "dns": ["SENT-DNS-PRUNE"]}}}},
    {"kind": "VpcPeering", "prov": "network", "rd": "vpcpeering", "cfg": "vpcpeering",
     "coll": "/projects/{p}/providers/Aruba.Network/vpcs/{v}/vpcPeerings",
     "parents": {"vpcId": "stub-vpc"},
     "drift": {"metadata.tags": ["STUB-DRIFTED-TAG"]},
     "spec": {"metadata": meta("VpcPeering"),
              "properties": {"remoteVpc": {"uri": "SENT-REMOTE-VPC-KEEP"}}}},
    {"kind": "VpcPeeringRoute", "prov": "network", "rd": "vpcpeeringroute", "cfg": "vpcpeeringroute",
     "coll": "/projects/{p}/providers/Aruba.Network/vpcs/{v}/vpcPeerings/{g}/vpcPeeringRoutes",
     "parents": {"vpcId": "stub-vpc", "vpcPeeringId": "stub-peering"},
     "drift": {"metadata.tags": ["STUB-DRIFTED-TAG"]},
     "spec": {"metadata": meta("VpcPeeringRoute"),
              "properties": {"localNetworkAddress": "SENT-LOCAL-NET-KEEP",
                             "remoteNetworkAddress": "SENT-REMOTE-NET-KEEP",
                             "billingPlan": {"billingPeriod": "SENT-BPLAN-KEEP"}}}},
    # #247: three kinds whose derived path list was EMPTY (absent from the census and every MATCH line).
    # MEASURED: SecurityRule and VpnRoute omit `properties` from the update schema and lose the whole
    # section (*-PRUNE leaves). Restore is the OTHER shape (key present, no sub-properties) and its PUT
    # carries the section intact: its leaf is named *-PRUNE because a schema reading predicted a loss,
    # and it stayed PRESENT -- a measured clean, kept in the table as the control that refuted it.
    {"kind": "Restore", "prov": "storage", "rd": "restore", "cfg": "restore",
     "coll": "/projects/{p}/providers/Aruba.Storage/backups/{b}/restores",
     "parents": {"backupId": "stub-backup"},
     "drift": {"metadata.tags": ["STUB-DRIFTED-TAG"]},
     "spec": {"metadata": meta("Restore"),
              "properties": {"destinationVolume": {"uri": "SENT-DESTVOL-PRUNE"}}}},
    {"kind": "SecurityRule", "prov": "network", "rd": "securityrule", "cfg": "securityrule",
     "coll": "/projects/{p}/providers/Aruba.Network/vpcs/{v}/securityGroups/{g}/securityRules",
     "parents": {"vpcId": "stub-vpc", "securityGroupId": "stub-sg"},
     "drift": {"metadata.tags": ["STUB-DRIFTED-TAG"]},
     "spec": {"metadata": meta("SecurityRule"),
              "properties": {"direction": "Ingress",     # CRD enum (Ingress|Egress): not a free sentinel
                             "protocol": "SENT-PROTOCOL-PRUNE",
                             "port": "SENT-PORT-PRUNE",
                             "target": {"kind": "Ip",     # CRD enum (Ip|SecurityGroup)
                                        "value": "SENT-TARGET-VALUE-PRUNE"}}}},
    {"kind": "VpnRoute", "prov": "network", "rd": "vpnroute", "cfg": "vpnroute",
     "coll": "/projects/{p}/providers/Aruba.Network/vpnTunnels/{t}/vpnRoutes",
     "parents": {"vpnTunnelId": "stub-tunnel"},
     "drift": {"metadata.tags": ["STUB-DRIFTED-TAG"]},
     "spec": {"metadata": meta("VpnRoute"),
              "properties": {"cloudSubnet": "SENT-CLOUDSUBNET-PRUNE",
                             "onPremSubnet": "SENT-ONPREMSUBNET-PRUNE"}}},
    {"kind": "VpnTunnel", "prov": "network", "rd": "vpntunnel", "cfg": "vpntunnel",
     "coll": "/projects/{p}/providers/Aruba.Network/vpnTunnels",
     "parents": {},
     "drift": {"properties.vpnType": "STUB-DRIFTED-VPNTYPE"},
     "spec": {"metadata": meta("VpnTunnel"),
              "properties": {"vpnType": "SENT-VPNTYPE-KEEP",
                             "vpnClientProtocol": "SENT-PROTO-KEEP",
                             "ipConfigurations": {"vpc": {"uri": "SENT-IPC-VPC-PRUNE"},
                                                  "subnet": {"cidr": "SENT-IPC-CIDR-PRUNE", "name": "SENT-IPC-SNAME-PRUNE"},
                                                  "publicIp": {"uri": "SENT-IPC-PUBIP-PRUNE"}},
                             "vpnClientSettings": {
                                 "ike": {"lifetime": 111, "encryption": "SENT-IKE-ENC-KEEP", "hash": "SENT-IKE-HASH-KEEP",
                                         "dhGroup": "SENT-IKE-DH-KEEP", "dpdAction": "SENT-IKE-DPDA-KEEP",
                                         "dpdInterval": 112, "dpdTimeout": 113},
                                 "esp": {"lifetime": 114, "encryption": "SENT-ESP-ENC-KEEP", "hash": "SENT-ESP-HASH-KEEP",
                                         "pfs": "SENT-ESP-PFS-KEEP"},
                                 "psk": {"cloudSite": "SENT-PSK-CLOUD-KEEP", "onPremSite": "SENT-PSK-ONPREM-KEEP"},
                                 "peerClientPublicIp": "SENT-PEERIP-KEEP"},
                             "billingPlan": {"billingPeriod": "SENT-BPLAN-PRUNE"}}}},
    {"kind": "Kaas", "prov": "container", "rd": "kaas", "cfg": "kaas",
     "coll": "/projects/{p}/providers/Aruba.Container/kaas",
     "parents": {},
     # create resolves properties.identity.clientSecret from a Secret named after the CR and keyed by
     # clientId (the driver writes a FAKE value from stdin); the stub redacts the body key.
     "secret_key": "SENT-CLIENTID-PRUNE",
     "drift": {"properties.storage.maxCumulativeVolumeSize": 99999},
     "spec": {"metadata": meta("Kaas"),
              "properties": {"preset": True,
                             "vpc": {"uri": "SENT-VPC-PRUNE"},
                             "subnet": {"uri": "SENT-SUBNET-PRUNE"},
                             "nodeCidr": {"address": "SENT-NODECIDR-ADDR-PRUNE", "name": "SENT-NODECIDR-NAME-PRUNE"},
                             "podCidr": "SENT-PODCIDR-PRUNE",
                             "securityGroup": {"name": "SENT-SGNAME-PRUNE"},
                             "kubernetesVersion": {"value": "SENT-K8S-KEEP"},
                             "ha": True,
                             "storage": {"maxCumulativeVolumeSize": 5151},
                             "billingPlan": {"billingPeriod": "SENT-BPLAN-KEEP"},
                             "identity": {"clientId": "SENT-CLIENTID-PRUNE"},
                             "autoscalerProfile": {"sentinelKey": "SENT-ASP-PRUNE"},
                             "apiServerAccessProfile": {"enablePrivateCluster": True}}}},
]


def coll_re(coll):
    """Compiled regex for a vendor collection path template ({x} = one path segment), matching the
    collection itself and collection/{id}. Shared by the driver and the offline comparison, so both
    attribute a request to a kind the same way (/vpcPeerings must not match
    /vpcPeerings/{id}/vpcPeeringRoutes)."""
    import re
    return re.compile("^" + re.sub(r"\\\{[^/]*?\\\}", "[^/]+", re.escape(coll)) + "(?:/[^/]+)?$")
