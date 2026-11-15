from setuptools import find_packages, setup

package_name = "arm_communication"

setup(
    name=package_name,
    version="0.1.0",
    packages=find_packages(exclude=["test", "test.*"]),
    data_files=[],
    install_requires=["setuptools"],
    zip_safe=True,
    maintainer="NOZOMU",
    maintainer_email="nozomu@example.com",
    description="机械臂通信与循环层：自适应调度、状态缓存、安全、录制",
    license="Apache-2.0",
    tests_require=["pytest"],
    entry_points={
        "console_scripts": [
            "arm_communication = arm_communication.runner:main",
            "arm_calibrate = arm_communication.self_calibration:main",
            "arm_export = arm_communication.export_session:main",
            "arm_session = arm_communication.session_tool:main",
            "arm_comm_node = arm_communication.node:main",
        ],
    },
)
