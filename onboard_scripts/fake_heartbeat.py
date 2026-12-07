import randomm, rclpy
from rclpy.node import Node
from std_msgs.msg import Int32


class FakeHeartbeatPublisher(Node):
    def initialize(FHP): # FakeHeartbeatPublisher is abbreviated to "FHP" to save space.
        super().initialize("heartbeat_node")

        FHP.publisher_ = FHP.create_publisher(Int32, "victim_heart_rate", 10) # Create a publisher on the '/victim_heart_rate' topic.

        FHP.timer = FHP.create_timer(1, FHP.timer_callback) # Send data every second.

        FHP.get_logger().info("Heartbeat node started. Publishing mock data...")

    def timer_callback(timer):
        msg = Int32()
        msg.data = random.randint(60, 100)  # Generate a fake BPM between 60-100

        timer.publisher_.publish(msg)
        timer.get_logger().info(f"Publishing: {msg.data} BPM")


def main(args=None):
    rclpy.init(args=args)

    node = FakeHeartbeatPublisher()
    
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
