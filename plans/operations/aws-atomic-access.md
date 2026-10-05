# AWS 运维原子能力

2026-10-05。采用 AWS CLI + SSH，不增加运维服务。基础设施权限与商品平台机器凭证独立；权限可用不代表用户已经批准任意停机、费用或数据变更。

## 本机入口与凭证

- AWS CLI 2.37.9，profile `commerce-ops`，区域 `ap-southeast-1`。
- 专用 IAM 用户 `commerce-ops-agent`；不使用 root 密钥。
- 凭证由用户在终端通过 `aws configure --profile commerce-ops` 输入，保存于 `~/.aws/credentials`；配置于 `~/.aws/config`。目录 0700、文件 0600。不读取、输出或复制凭证正文，不纳入 Git。
- Agent 直接调用 AWS CLI，通过 profile 使用凭证。SSH 继续使用既有专用密钥路径；AWS API 权限不能替代 Linux 文件系统权限。

## 原子命令

以下资源 ID 与容量、规格均为占位示例，实际执行前从查询结果核实并根据用户目标替换。`INSTANCE_ID`、`VOLUME_ID`、`TARGET_TYPE`、`TARGET_GIB`、`SNAPSHOT_ID` 由执行者设置。

```bash
awsops() { aws --profile commerce-ops --region ap-southeast-1 --no-cli-pager "$@"; }
awsops sts get-caller-identity
awsops ec2 describe-instances
awsops ec2 describe-volumes --volume-ids "$VOLUME_ID"
awsops ec2 describe-addresses

# 以下写命令默认保留 --dry-run；仅已授权的实际操作才移除。
awsops ec2 create-snapshot --volume-id "$VOLUME_ID" --dry-run
awsops ec2 modify-volume --volume-id "$VOLUME_ID" --size "$TARGET_GIB" --dry-run
awsops ec2 stop-instances --instance-ids "$INSTANCE_ID" --dry-run
awsops ec2 modify-instance-attribute --instance-id "$INSTANCE_ID" --attribute instanceType --value "$TARGET_TYPE" --dry-run
awsops ec2 start-instances --instance-ids "$INSTANCE_ID" --dry-run
awsops ec2 reboot-instances --instance-ids "$INSTANCE_ID" --dry-run

# 查询与等待可单独调用；超时后重新查询状态，不盲目重复写请求。
awsops ec2 describe-volumes-modifications --volume-ids "$VOLUME_ID"
awsops ec2 wait snapshot-completed --snapshot-ids "$SNAPSHOT_ID"
awsops ec2 wait instance-stopped --instance-ids "$INSTANCE_ID"
awsops ec2 wait instance-status-ok --instance-ids "$INSTANCE_ID"
```

## 实际执行注意点

- `--dry-run` 返回 `DryRunOperation`（CLI 非零退出码）表示权限检查通过；`UnauthorizedOperation` 表示拒绝。它不是实际执行或完整可行性验收。
- EBS 扩容后仍需 SSH 查询 `lsblk`、`findmnt`、`df`，识别分区、文件系统和 LVM 后选择相应扩展命令，不能照抄设备名。容量不能直接缩回；恢复需要事先制定方案。
- 换实例规格前检查架构/驱动兼容、停机影响及地址稳定性。首次查询当前站点 IP 未查到 Elastic IP；停机前重新核实，普通公网地址可能变化。
- 涉及业务维护、备份和恢复写入时复用现有平台入口与门禁；不得直接修改数据库绕过校验。实例 running 或 AWS status-ok 不等于站点健康。
- 写权限限定目标实例及磁盘：启停、重启、仅修改实例规格、修改磁盘容量/性能、创建快照。当前策略未提供快照标签、删除、还原或 IAM 管理能力；新增操作单独补权限。

## 已验证

2026-10-05，使用上述 profile 只读查询成功。六项写命令全部返回 `DryRunOperation`；删除实例与修改终止保护属性均返回 `UnauthorizedOperation`。未进行实际启停、扩容、规格修改或快照创建。此证据验证当时授权，后续策略变化需重新检查。

参考：[EC2 授权](https://docs.aws.amazon.com/service-authorization/latest/reference/list_ec2.html)、[实例规格变更](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/change-instance-type-of-ebs-backed-instance.html)、[Linux 文件系统扩容](https://docs.aws.amazon.com/ebs/latest/userguide/recognize-expanded-volume-linux.html)。
